"""Rust database access through Diesel (translated) and SeaORM (counted).

Diesel: the `table!` schema (schema.rs) gives the tables, columns and primary keys; `joinable!` gives the join
keys. A query DSL chain that reaches an executor (`load`, `first`, `get_result(s)`, `execute`, `load_stream`)
becomes SQL:

    users::table.filter(users::id.eq(x)).inner_join(posts::table).select(users::name).order(users::id.desc())
        .limit(10).load(conn)
    -> SELECT users.name FROM users INNER JOIN posts ON posts.user_id = users.id WHERE users.id = ?
       ORDER BY users.id DESC LIMIT 10

`diesel::insert_into / update / delete` likewise. A query kept in a variable (`let mut q = t::table.into_boxed()`)
and extended later is followed inside its function; a step added inside an `if`, `match` or loop is a
«run-time part». A helper function that returns the start of a query (`Self::joins()`) is read where it is
defined. A method this reader does not know (a project's own extension trait) is kept as a run-time part.

Nothing is invented: a chain whose root table cannot be resolved is counted, with the reason.
"""

from __future__ import annotations

import re
from pathlib import Path

from tree_sitter import Node

from .base import RawSite, part_text, trim
from .orm_jpa import OrmTable
from .orm_stats import Stats

STATS = Stats()
TABLES: list = []

# With joins and no explicit select, the columns of every joined table are listed up to this many; past it
# each table is written `t.*`. A setting: `[discover] orm_max_select_columns`.
DEFAULT_MAX_SELECT_COLUMNS = 400
MAX_SELECT_COLUMNS = DEFAULT_MAX_SELECT_COLUMNS
# How many helper functions deep a query's start is followed. A setting: `[discover] orm_helper_depth`.
DEFAULT_HELPER_DEPTH = 6
HELPER_DEPTH = DEFAULT_HELPER_DEPTH

EXECUTORS = {"load", "first", "get_result", "get_results", "execute", "load_stream", "load_iter"}
COMPARE = {"eq": "=", "ne": "<>", "gt": ">", "ge": ">=", "lt": "<", "le": "<=", "is_distinct_from": "IS DISTINCT FROM",
           "is_not_distinct_from": "IS NOT DISTINCT FROM", "like": "LIKE", "not_like": "NOT LIKE", "ilike": "ILIKE",
           "not_ilike": "NOT ILIKE", "contains": "@>", "is_contained_by": "<@", "overlaps_with": "&&", "concat": "||",
           "similar_to": "SIMILAR TO"}
AGG = {"count": "COUNT", "max": "MAX", "min": "MIN", "sum": "SUM", "avg": "AVG", "lower": "LOWER", "upper": "UPPER",
       "coalesce": "COALESCE", "count_distinct": "COUNT(DISTINCT", "length": "LENGTH", "date": "DATE", "any": "ANY",
       "all": "ALL", "array_agg": "ARRAY_AGG", "greatest": "GREATEST", "least": "LEAST", "nullif": "NULLIF"}
QUERY_STEPS = {"filter", "or_filter", "find", "select", "inner_join", "left_join", "left_outer_join", "order", "order_by",
               "then_order_by", "limit", "offset", "group_by", "having", "distinct", "distinct_on", "count", "into_boxed",
               "for_update", "returning", "values", "set"}
NOOP_STEPS = {"into_boxed", "nullable", "single_value", "as_query", "assume_not_null", "into_sql", "as_sql", "internal_into_boxed",
              "select_by", "tag", "aliased"}
TABLE_MACRO = re.compile(r"\btable!\s*\{")
JOINABLE = re.compile(r"\bjoinable!\s*\(\s*(\w+)\s*->\s*(\w+)\s*\(\s*(\w+)\s*\)\s*\)")
ALIAS_MACRO = re.compile(r"\balias!\s*\(([^)]*)\)")


def _txt(node: Node | None) -> str:
    return node.text.decode("utf-8", "replace") if node is not None else ""


def _ph(node: Node | str) -> str:
    text = node if isinstance(node, str) else _txt(node)
    return "«" + part_text(text).replace("»", ">").replace("«", "<") + "»"


# ---------------------------------------------------------------------------------------------- schema
class Schema:
    def __init__(self) -> None:
        self.tables: dict[str, dict] = {}        # rust module name -> {sql, columns{rust: sql}, pk[], at}
        self.joins: dict[tuple[str, str], str] = {}     # (child, parent) -> foreign key column of child
        self.aliases: dict[str, str] = {}        # alias name -> table module

    def read(self, rel: str, text: str) -> None:
        for m in TABLE_MACRO.finditer(text):
            end = _balanced(text, m.end() - 1, "{", "}")
            if end < 0:
                continue
            body = text[m.end():end - 1]
            body = re.sub(r"//[^\n]*", "", body)
            hm = re.search(r"((?:#\[[^\]]*\]\s*)*)(?:(\w+)\s*\.\s*)?(\w+)\s*(?:\(([^)]*)\))?\s*\{", body)
            if hm is None:
                continue
            attrs, schema, name, pk = hm.group(1), hm.group(2), hm.group(3), hm.group(4)
            sql_name = re.search(r'sql_name\s*=\s*"([^"]+)"', attrs or "")
            cols_end = _balanced(body, hm.end() - 1, "{", "}")
            cols_text = body[hm.end():cols_end - 1] if cols_end > 0 else body[hm.end():]
            columns: dict[str, str] = {}
            types: dict[str, str] = {}
            pending = ""
            for cm in re.finditer(r'((?:#\[[^\]]*\]\s*)*)(\w+)\s*->\s*([^,\n]+(?:<[^>]*>)?)', cols_text):
                sn = re.search(r'sql_name\s*=\s*"([^"]+)"', cm.group(1) or "")
                columns[cm.group(2)] = sn.group(1) if sn else cm.group(2)
                types[cm.group(2)] = cm.group(3).strip().rstrip(",")
            if not columns:
                continue
            table_sql = (schema + "." if schema else "") + (sql_name.group(1) if sql_name else name)
            keys = [k.strip() for k in (pk or "id").split(",") if k.strip()]
            self.tables[name] = {"sql": table_sql, "columns": columns, "types": types, "pk": keys,
                                 "at": f"{rel}:{text.count(chr(10), 0, m.start()) + 1}"}
        for m in JOINABLE.finditer(text):
            self.joins[(m.group(1), m.group(2))] = m.group(3)
        for m in ALIAS_MACRO.finditer(text):
            for part in m.group(1).split(","):
                am = re.match(r"\s*([\w:]+)\s+as\s+(\w+)", part)
                if am:
                    self.aliases[am.group(2)] = am.group(1).split("::")[-1]

    def orm_tables(self) -> list[OrmTable]:
        out = []
        for name, t in self.tables.items():
            pk = [t["columns"].get(k, k) for k in t["pk"]]
            out.append(OrmTable(
                name=t["sql"], columns=[{"name": sql, "type": t["types"].get(rust, "")} for rust, sql in t["columns"].items()],
                defined_at=[t["at"]], primary_key=", ".join(pk),
                indexes=[{"name": "", "columns": pk, "unique": True, "primary": True}], source="diesel"))
        return out


def _balanced(text: str, start: int, open_: str, close: str) -> int:
    depth, i, n = 0, start, len(text)
    while i < n:
        c = text[i]
        if c == open_:
            depth += 1
        elif c == close:
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return -1


# --------------------------------------------------------------------------------------------- queries
class Skip(Exception):
    pass


class Query:
    def __init__(self) -> None:
        self.kind = "select"
        self.root = ""               # table module of the FROM / target
        self.tables: list[str] = []  # table modules in the statement, in join order
        self.from_sql = ""
        self.joins: list[str] = []
        self.where: list[str] = []
        self.select: list[str] = []
        self.order: list[str] = []
        self.group: list[str] = []
        self.having: list[str] = []
        self.limit = ""
        self.offset = ""
        self.distinct = ""
        self.tail: list[str] = []
        self.sets: list[str] = []
        self.columns: list[str] = []
        self.values: list[str] = []
        self.conflict = ""
        self.returning: list[str] = []
        self.count = False
        self.executor = ""
        self.unknown: list[str] = []
        self.runtime = False
        self.last = ""


class File:
    """Use declarations by scope, and the calls of one Rust file."""

    def __init__(self, rs, diesel: "Diesel"):
        self.rs = rs
        self.d = diesel
        self.uses: dict[int, dict[str, list[str]]] = {}     # scope node id (0 = file) -> local name -> path
        self.globs: dict[int, list[list[str]]] = {}
        self._collect(rs.root, 0)

    def _collect(self, node: Node, scope: int) -> None:
        from .rust import expand_use
        stack = [(node, scope)]
        while stack:
            n, sc = stack.pop()
            for c in n.children:
                if c.type == "use_declaration":
                    try:
                        found = expand_use(_txt(c))
                    except Exception:
                        continue
                    for local, full in found.items():
                        if local == "*":
                            self.globs.setdefault(sc, []).extend(g for g in full if g)
                        else:
                            self.uses.setdefault(sc, {})[local] = full
                elif c.type in ("function_item", "block", "impl_item", "mod_item", "declaration_list", "closure_expression"):
                    stack.append((c, c.id if c.type in ("block", "declaration_list") else sc))
                elif c.child_count:
                    stack.append((c, sc))

    def lookup(self, name: str, at: Node) -> list[str] | None:
        n = at
        while n is not None:
            if n.type in ("block", "declaration_list"):
                hit = self.uses.get(n.id, {}).get(name)
                if hit is not None:
                    return hit
            n = n.parent
        return self.uses.get(0, {}).get(name)

    def glob_paths(self, at: Node) -> list[list[str]]:
        out: list[list[str]] = []
        n = at
        while n is not None:
            if n.type in ("block", "declaration_list"):
                out.extend(self.globs.get(n.id, ()))
            n = n.parent
        out.extend(self.globs.get(0, ()))
        return out


class Diesel:
    def __init__(self, ctx, schema: Schema):
        self.ctx = ctx
        self.s = schema
        self.files: dict[str, File] = {}
        self.depth = 0

    def file(self, rs) -> File:
        f = self.files.get(rs.rel)
        if f is None:
            f = File(rs, self)
            self.files[rs.rel] = f
        return f

    # ---- paths ------------------------------------------------------------------------------------
    def path(self, f: File, node: Node) -> tuple[str, str] | None:
        """(table module, column or "" for the table itself) for a path expression, or None."""
        text = re.sub(r"\s+", "", _txt(node))
        if not re.fullmatch(r"[A-Za-z_][\w:]*", text):
            return None
        segs = text.split("::")
        if len(segs) == 1 and self._shadowed(node, segs[0]):
            return None                  # a local variable or parameter with the name of a table
        head = f.lookup(segs[0], node)
        if head is not None:
            segs = head + segs[1:]
        elif segs[0] in ("self", "crate", "super"):
            segs = segs[1:]
        t = self.s.tables
        bare = head is None and len(segs) == 1
        # [.., T, "table"] | [.., T, "dsl", T] | [.., T, col] | [.., T, "dsl"|"columns", col] | [.., T, "star"]
        for i in range(len(segs) - 1, -1, -1):
            if bare:
                break                    # an unimported bare name: a local variable, unless a glob import has it
            seg = segs[i]
            if seg in t:
                rest = [x for x in segs[i + 1:] if x not in ("dsl", "columns")]
                if not rest or rest == ["table"] or rest == [seg]:
                    return seg, ""
                if len(rest) == 1 and rest[0] in t[seg]["columns"]:
                    return seg, rest[0]
                if rest in (["star"], ["all_columns"]):
                    return seg, "*"
                return None
        if len(segs) == 1:
            name = segs[0]
            if name in self.s.aliases and f.lookup(name, node) is None:
                return None
            for g in f.glob_paths(node):
                gs = [x for x in g if x not in ("dsl", "columns")]
                if gs and gs[-1] in t:
                    if name in t[gs[-1]]["columns"]:
                        return gs[-1], name
                    if name == gs[-1]:
                        return gs[-1], ""
        return None

    @staticmethod
    def _shadowed(node: Node, name: str) -> bool:
        fn = node.parent
        while fn is not None and fn.type != "function_item":
            fn = fn.parent
        if fn is None:
            return False
        before = fn.text[: max(0, node.start_byte - fn.start_byte)].decode("utf-8", "replace")
        n = re.escape(name)
        return bool(re.search(rf"\blet\s+(?:mut\s+)?{n}\b|[(,|]\s*(?:mut\s+)?{n}\s*:|\bfor\s+{n}\s+in\b|\|\s*{n}\s*[,|]|\b(?:Some|Ok)\({n}\)", before))

    def col(self, table: str, column: str, alias: str = "") -> str:
        t = self.s.tables[table]
        q = alias or t["sql"]
        if column == "*":
            return ", ".join(f"{q}.{c}" for c in t["columns"].values())
        return f"{q}.{t['columns'].get(column, column)}"

    # ---- expressions ------------------------------------------------------------------------------
    @staticmethod
    def strip(node: Node | None) -> Node | None:
        while node is not None and node.type in ("await_expression", "try_expression", "reference_expression",
                                                 "parenthesized_expression", "unary_expression") and node.named_child_count >= 1:
            if node.type == "unary_expression" and not _txt(node).startswith(("&", "*")):
                break
            node = node.named_children[-1] if node.type == "reference_expression" else node.named_children[0]
        return node

    @staticmethod
    def call_parts(node: Node) -> tuple[Node | None, str, list[Node]] | None:
        """(receiver or None, function / method name, arguments) of a call expression."""
        if node.type != "call_expression":
            return None
        fn = node.child_by_field_name("function")
        args = node.child_by_field_name("arguments")
        arglist = [a for a in args.named_children if a.type not in ("line_comment", "block_comment")] if args is not None else []
        if fn is not None and fn.type == "generic_function":
            fn = fn.child_by_field_name("function")
        if fn is None:
            return None
        if fn.type == "field_expression":
            return fn.child_by_field_name("value"), _txt(fn.child_by_field_name("field")), arglist
        return None, _txt(fn).split("::")[-1].strip(), arglist

    def value(self, f: File, node: Node) -> str:
        node = self.strip(node)
        if node is None:
            return "?"
        t = node.type
        if t in ("integer_literal", "float_literal"):
            return re.sub(r"_|[iuf](8|16|32|64|128|size)$", "", _txt(node))
        if t == "boolean_literal":
            return _txt(node).upper()
        if t == "string_literal":
            return "'" + _txt(node)[1:-1].replace("'", "''") + "'"
        e = self.expr(f, node, strict=True)
        if e is None and t == "call_expression" and self._mentions_schema(_txt(node)):
            return _ph(node)
        return e if e is not None else "?"

    def _mentions_schema(self, text: str) -> bool:
        return any(m.group(1) in self.s.tables for m in re.finditer(r"\b(\w+)::\w+", text))

    def _unused(self) -> str:
        return "?"

    def expr(self, f: File, node: Node | None, strict: bool = False, alias: str = "") -> str | None:
        """A column expression, predicate or order item as SQL. With `strict`, None when it is not a Diesel
        expression (a Rust value); otherwise a «run-time part»."""
        node = self.strip(node)
        if node is None:
            return None if strict else "«?»"
        self.depth += 1
        try:
            if self.depth > 40:
                return None if strict else _ph(node)
            t = node.type
            if t in ("identifier", "scoped_identifier"):
                p = self.path(f, node)
                if p is not None:
                    return self.s.tables[p[0]]["sql"] if not p[1] else self.col(p[0], p[1], alias)
                last = _txt(node).split("::")[-1]
                if last == "now" and re.fullmatch(r"(?:[\w:]*dsl::)?now", _txt(node)) and not self._shadowed(node, "now"):
                    return "CURRENT_TIMESTAMP"
                if last in ("count_star",):
                    return "COUNT(*)"
                return None if strict else _ph(node)
            if t == "tuple_expression":
                parts = [self.expr(f, c, strict, alias) for c in node.named_children]
                if any(p is None for p in parts):
                    return None
                return ", ".join(parts)
            if t == "binary_expression":
                left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
                op = _txt(node.child_by_field_name("operator"))
                le = self.expr(f, left, True, alias)
                if le is None:
                    return None if strict else _ph(node)
                return f"({le} {op} {self.value(f, right)})"
            if t == "macro_invocation" or t == "closure_expression":
                return None if strict else _ph(node)
            if t != "call_expression":
                return None if strict else _ph(node)
            parts = self.call_parts(node)
            if parts is None:
                return None if strict else _ph(node)
            recv, name, args = parts
            if recv is None:
                if name == "not" and args:
                    return "NOT (" + (self.expr(f, args[0], False, alias) or "") + ")"
                if name in ("exists", "not_exists") and args:
                    sub = self.subquery(f, args[0])
                    return ("NOT " if name == "not_exists" else "") + "EXISTS (" + sub + ")"
                if name == "count_star":
                    return "COUNT(*)"
                if name == "sql" and args and args[0].type in ("string_literal", "raw_string_literal"):
                    from .rust import decode_literal
                    raw = decode_literal(_txt(args[0]))
                    return raw if raw is not None else _ph(node)
                if name in AGG:
                    inner = ", ".join(self.value(f, a) for a in args)
                    return AGG[name] + "(" + inner + ")" + (")" if "(" in AGG[name] else "")
                if name == "now" and re.fullmatch(r"(?:[\w:]*dsl::)?now", re.sub(r"\s|\(.*", "", _txt(node))):
                    return "CURRENT_TIMESTAMP"
                return None if strict else _ph(node)
            # alias.field(col) / alias.fields((a, b))
            rtext = _txt(recv)
            if name in ("field", "fields") and args:
                aname = rtext.split("::")[-1]
                if aname in self.s.aliases:
                    return self.expr(f, args[0], strict, alias=aname)
            left = self.expr(f, recv, True, alias)
            if left is None:
                # a query used as an expression: table.filter(..).select(..) inside eq_any / exists
                if self.chain_root(f, node) is not None:
                    return "(" + self.subquery(f, node) + ")"
                return None if strict else _ph(node)
            if name in COMPARE and len(args) == 1:
                return f"{left} {COMPARE[name]} {self.value(f, args[0])}"
            if name in ("eq_any", "ne_all") and len(args) == 1:
                a = self.strip(args[0])
                inner = "?"
                if a is not None and self.chain_root(f, a) is not None:
                    inner = self.subquery(f, a)
                elif a is not None and a.type == "identifier":
                    decl = self._local(a)        # a subquery kept in a local variable
                    if decl is not None and self.chain_root(f, decl) is not None:
                        inner = self.subquery(f, decl)
                return f"{left} {'IN' if name == 'eq_any' else 'NOT IN'} ({inner})"
            if name in ("is_null", "is_not_null"):
                return f"{left} IS {'NOT ' if name == 'is_not_null' else ''}NULL"
            if name in ("and", "or") and len(args) == 1:
                return f"({left} {name.upper()} {self.expr(f, args[0], False, alias)})"
            if name in ("between", "not_between") and len(args) == 2:
                return f"{left} {'NOT ' if name == 'not_between' else ''}BETWEEN {self.value(f, args[0])} AND {self.value(f, args[1])}"
            if name in ("desc", "asc"):
                return f"{left} {name.upper()}"
            if name in ("nulls_first", "nulls_last"):
                return f"{left} NULLS {'FIRST' if name == 'nulls_first' else 'LAST'}"
            if name in ("nullable", "assume_not_null", "into_sql", "single_value", "aliased", "expression"):
                return left
            if name in ("is_true", "is_false"):
                return f"{left} = {'TRUE' if name == 'is_true' else 'FALSE'}"
            if name in ("retrieve_as_text", "retrieve_as_object", "retrieve_by_path_as_text") and args:
                return f"{left} ->> {self.value(f, args[0])}"
            if name in AGG and not args:
                return f"{AGG[name]}({left})"
            if name == "escape":
                return left
            return None if strict else _ph(node)
        finally:
            self.depth -= 1

    # ---- chains -----------------------------------------------------------------------------------
    def unroll(self, node: Node) -> tuple[Node, list[tuple[str, list[Node], Node]]]:
        """The root expression of a method chain and its steps, innermost first."""
        steps: list[tuple[str, list[Node], Node]] = []
        cur = self.strip(node)
        while cur is not None and cur.type == "call_expression":
            parts = self.call_parts(cur)
            if parts is None or parts[0] is None:
                break
            steps.append((parts[1], parts[2], cur))
            cur = self.strip(parts[0])
        steps.reverse()
        return cur, steps

    def chain_root(self, f: File, node: Node) -> tuple | None:
        """What a chain starts from: ("table", module) | ("alias", name) | ("dml", kind, call) | ("fn", node)."""
        root, _steps = self.unroll(node)
        return self.root_of(f, root)

    def root_of(self, f: File, root: Node | None) -> tuple | None:
        if root is None:
            return None
        if root.type in ("identifier", "scoped_identifier"):
            p = self.path(f, root)
            if p is not None and not p[1]:
                return ("table", p[0])
            name = _txt(root).split("::")[-1]
            if name in self.s.aliases:
                return ("alias", name)
            return None
        if root.type == "call_expression":
            parts = self.call_parts(root)
            if parts is None or parts[0] is not None:
                return None
            name = parts[1]
            fn_text = re.sub(r"\s+", "", _txt(root.child_by_field_name("function")))
            typed = re.search(r"(?:^|::)[A-Z]\w*(?:<[^>]*>)?::\w+$", fn_text) is not None
            if name in ("insert_into", "insert_or_ignore_into", "replace_into", "update", "delete", "select") and parts[2] and not typed:
                return ("dml", name, root)
            return ("fn", root)
        return None

    def helper(self, f: File, call: Node) -> tuple[File, Node] | None:
        """The tail expression of the function a call names, when it is found in this file or is unique."""
        parts = self.call_parts(call)
        if parts is None:
            return None
        name = parts[1]
        cands = [(f.rs, n) for n in f.rs.fns.get(name, ())]
        if not cands:
            cands = list(self.ctx.fns.get(name, ()))
        if len(cands) > 1:
            # `Crate::by_name(..)`: the one defined in an `impl Crate` block
            fn_text = re.sub(r"\s+", "", _txt(call.child_by_field_name("function")))
            owner = fn_text.split("::")[-2] if fn_text.count("::") >= 1 else ""
            owner = re.sub(r"<.*", "", owner)
            if owner and owner[:1].isupper() and owner != "Self":
                def impl_of(rs_fn):
                    n = rs_fn[1].parent
                    while n is not None and n.type != "impl_item":
                        n = n.parent
                    return re.sub(r"<.*", "", _txt(n.child_by_field_name("type"))).split("::")[-1] if n is not None else ""
                cands = [c for c in cands if impl_of(c) == owner]
        if len(cands) != 1:
            return None
        rs, fn = cands[0]
        body = fn.child_by_field_name("body")
        if body is None or not body.named_children:
            return None
        tail = body.named_children[-1]
        if tail.type == "expression_statement":
            inner = tail.named_children[0] if tail.named_children else None
            if inner is None or inner.type != "return_expression":
                return None
            tail = inner.named_children[0] if inner.named_children else None
        if tail is None or tail.type in ("let_declaration",):
            return None
        return self.file(rs), tail

    def start(self, f: File, q: Query, root: Node, depth: int = 0) -> None:
        r = self.root_of(f, root)
        if r is None and root is not None and root.type == "identifier" and depth < HELPER_DEPTH:
            decl = self._local(root)
            if decl is not None:
                droot, dsteps = self.unroll(decl)
                self.start(f, q, droot, depth + 1)
                for name, args, node in dsteps:
                    self.step(f, q, name, args, node, False)
                return
        if r is None:
            raise Skip("the query starts from a value built elsewhere (a parameter, a field or a macro)")
        if r[0] == "table":
            self._from(q, r[1])
        elif r[0] == "alias":
            base = self.s.aliases[r[1]]
            if base not in self.s.tables:
                raise Skip("alias of a table that is not in the schema")
            q.root = base
            q.tables.append(base)
            q.from_sql = f"{self.s.tables[base]['sql']} AS {r[1]}"
        elif r[0] == "dml":
            self._dml(f, q, r[1], r[2])
        else:
            if depth >= HELPER_DEPTH:
                raise Skip("query helper functions nested too deeply")
            bt = self._belonging_to(f, q, r[1])
            if bt:
                return
            h = self.helper(f, r[1])
            if h is None:
                raise Skip("the query starts from a function whose body is not found or not a query")
            hf, tail = h
            hroot, hsteps = self.unroll(tail)
            self.start(hf, q, hroot, depth + 1)
            for name, args, node in hsteps:
                self.step(hf, q, name, args, node, False)

    def _belonging_to(self, f: File, q: Query, call: Node) -> bool:
        """`Child::belonging_to(&parent)` (diesel associations): the child's rows whose foreign key is the parent's id.
        The key comes from the one `joinable!(child -> parent (fk))` of the child table, or `parent_id` of the parent type."""
        parts = self.call_parts(call)
        if parts is None or parts[1] not in ("belonging_to", "query") or (parts[1] == "belonging_to" and not parts[2]):
            return False
        fn_text = re.sub(r"\s+", "", _txt(call.child_by_field_name("function")))
        model = re.sub(r"<.*", "", fn_text.split("::")[-2]) if "::" in fn_text else ""
        if model == "Self":
            n = call.parent
            while n is not None and n.type != "impl_item":
                n = n.parent
            model = re.sub(r"<.*", "", _txt(n.child_by_field_name("type"))).split("::")[-1] if n is not None else ""
        table = self.d_models().get(model)
        if parts[1] == "query":
            # `Model::query()` (derive(HasQuery)): the model's table, its columns selected
            if table is None or parts[2] or not self._has_query(model):
                return False
            self._from(q, table)
            return True
        if table is None:
            return False
        parent = self._value_model(self.strip(parts[2][0])) if self.strip(parts[2][0]) is not None and self.strip(parts[2][0]).type in ("identifier", "self") else None
        fks = [fk for (child, par), fk in self.s.joins.items() if child == table and (parent is None or par == parent)]
        if len(fks) != 1:
            raise Skip("belonging_to: the foreign key of the association is not known")
        self._from(q, table)
        q.where.append(f"{self.col(table, fks[0])} = {_ph(_txt(parts[2][0]) + '.id')}")
        return True

    def _has_query(self, model: str) -> bool:
        """The model derives `HasQuery` (diesel 2.3), so `Model::query()` is its table."""
        found = getattr(self, "_hasquery", None)
        if found is None:
            found = set()
            pat = re.compile(rb"derive\([^)]*\bHasQuery\b[^)]*\)\]\s*(?:#\[[^\]]*\]\s*|///[^\n]*\n\s*)*(?:pub(?:\([^)]*\))?\s+)?struct\s+(\w+)", re.S)
            for rs in self.ctx.files.values():
                if b"HasQuery" in rs.src:
                    found.update(m.group(1).decode() for m in pat.finditer(rs.src))
            self._hasquery = found
        return model in found

    def _from(self, q: Query, table: str) -> None:
        q.root = table
        q.tables.append(table)
        q.from_sql = self.s.tables[table]["sql"]

    def _target(self, f: File, q: Query, node: Node) -> None:
        """The target of update / delete: a table, or a table narrowed with find / filter."""
        root, steps = self.unroll(node)
        r = self.root_of(f, root)
        if r is None and root is not None and root.type == "identifier":
            decl = self._local(root)
            if decl is not None:
                self._target(f, q, decl)
                for name, args, n in steps:
                    self.step(f, q, name, args, n, False)
                return
        if r is None and not steps and root is not None and root.type in ("identifier", "self"):
            model = self._value_model(root)
            if model is not None:
                self._from(q, model)
                for key in self.s.tables[model]["pk"]:
                    q.where.append(f"{self.col(model, key)} = ?")
                return
        if r is None or r[0] not in ("table",):
            if r is not None and r[0] == "fn":
                h = self.helper(f, r[1])
                if h is not None:
                    self._target(h[0], q, h[1])
                    for name, args, n in steps:
                        self.step(f, q, name, args, n, False)
                    return
            raise Skip("update / delete target is not a table of the schema")
        self._from(q, r[1])
        for name, args, n in steps:
            self.step(f, q, name, args, n, False)

    def _dml(self, f: File, q: Query, name: str, call: Node) -> None:
        args = self.call_parts(call)[2]
        if name in ("insert_into", "insert_or_ignore_into", "replace_into"):
            q.kind = "insert"
            p = self.path(f, self.strip(args[0]))
            if p is None or p[1]:
                raise Skip("insert target is not a table of the schema")
            self._from(q, p[0])
            if name == "insert_or_ignore_into":
                q.conflict = "ON CONFLICT DO NOTHING"
        elif name == "update":
            q.kind = "update"
            self._target(f, q, args[0])
        elif name == "delete":
            q.kind = "delete"
            self._target(f, q, args[0])
        else:
            q.kind = "select"
            q.select = [self.expr(f, args[0]) or "«?»"]

    def subquery(self, f: File, node: Node) -> str:
        q = Query()
        root, steps = self.unroll(node)
        try:
            self.start(f, q, root)
            for name, args, n in steps:
                self.step(f, q, name, args, n, False)
        except Skip:
            return _ph(node)
        return self.sql(q)

    def _assignments(self, f: File, q: Query, arg: Node) -> list[tuple[str, str]] | None:
        """`col.eq(v)` or a tuple of them as (column, value) pairs; None for a struct (Insertable / AsChangeset)."""
        arg = self.strip(arg)
        items = arg.named_children if arg is not None and arg.type == "tuple_expression" else [arg]
        out = []
        for it in items:
            it = self.strip(it)
            parts = self.call_parts(it) if it is not None and it.type == "call_expression" else None
            if parts is None or parts[0] is None or parts[1] != "eq" or len(parts[2]) != 1:
                return None
            p = self.path(f, self.strip(parts[0]))
            if p is None or not p[1]:
                return None
            out.append((self.s.tables[p[0]]["columns"].get(p[1], p[1]), self.value(f, parts[2][0])))
        return out or None

    def step(self, f: File, q: Query, name: str, args: list[Node], node: Node, conditional: bool) -> None:
        if name in EXECUTORS:
            q.executor = name
            if name == "first" and not q.limit:
                q.limit = "1"
            return
        if q.executor:
            return                       # after the executor: result handling
        if conditional:
            text = _ph(name + "(" + ", ".join(_txt(a) for a in args) + ")")
            if name in ("filter", "or_filter", "find"):
                q.where.append(text)
            elif name in ("order", "order_by", "then_order_by", "then_order"):
                q.order.append(text)
            elif name == "limit":
                q.limit = q.limit or text
            elif name == "offset":
                q.offset = q.offset or text
            elif name in ("inner_join", "left_join", "left_outer_join"):
                q.joins.append(("INNER JOIN " if name == "inner_join" else "LEFT JOIN ") + text + " ON TRUE")
            elif name not in NOOP_STEPS:
                q.tail.append(text)
            return
        if name in NOOP_STEPS:
            return
        if name in ("filter", "or_filter", "having") and args:
            target = q.having if name == "having" else q.where
            piece = self.expr(f, args[0]) or _ph(args[0])
            if name == "or_filter" and target:
                target[:] = ["(" + " AND ".join(target) + " OR " + piece + ")"]
            else:
                target.append(piece)
        elif name == "find" and args:
            pk = self.s.tables[q.root]["pk"]
            a = self.strip(args[0])
            vals = a.named_children if a is not None and a.type == "tuple_expression" else [a]
            for k, key in enumerate(pk):
                q.where.append(f"{self.col(q.root, key)} = " + ("?" if k >= len(vals) or len(vals) != len(pk) else self.value(f, vals[k])))
        elif name in ("inner_join", "left_join", "left_outer_join") and args:
            self._join(f, q, "INNER JOIN" if name == "inner_join" else "LEFT JOIN", args[0])
        elif name in ("select", "returning") and args:
            first = self.strip(args[0])
            items = first.named_children if first is not None and first.type == "tuple_expression" else [args[0]]
            cols = []
            for it in items:
                e = self.expr(f, it, True)
                model = self._model_table(f, it) if e is None else None
                if model is not None:
                    e = ", ".join(self.col(model, c) for c in self.s.tables[model]["columns"])
                cols.append(e if e is not None else _ph(it))
            if name == "select":
                q.select = cols
            else:
                q.returning = cols
        elif name in ("order", "order_by") and args:
            q.order = [self.expr(f, args[0]) or _ph(args[0])]
        elif name in ("then_order_by", "then_order") and args:
            q.order.append(self.expr(f, args[0]) or _ph(args[0]))
        elif name == "limit" and args:
            q.limit = self._num(args[0])
        elif name == "offset" and args:
            q.offset = self._num(args[0])
        elif name == "distinct":
            q.distinct = "DISTINCT "
        elif name == "distinct_on" and args:
            q.distinct = "DISTINCT ON (" + (self.expr(f, args[0]) or _ph(args[0])) + ") "
        elif name == "group_by" and args:
            q.group.append(self.expr(f, args[0]) or _ph(args[0]))
        elif name == "count":
            q.count = True
        elif name in ("for_update", "for_share", "for_no_key_update", "for_key_share"):
            q.tail.append(name.upper().replace("_", " "))
        elif name in ("skip_locked", "no_wait"):
            q.tail.append("SKIP LOCKED" if name == "skip_locked" else "NOWAIT")
        elif name == "values" and args:
            pairs = self._assignments(f, q, args[0])
            if pairs is not None:
                q.columns, q.values = [c for c, _ in pairs], [v for _, v in pairs]
            else:
                form = trim(_txt(args[0]).lstrip("&"), 50)
                q.columns, q.values = ["«" + form + " columns»"], ["«" + form + "»"]
        elif name == "default_values":
            q.columns, q.values = [], []
            q.tail.append("DEFAULT VALUES")
        elif name == "set" and args:
            pairs = self._assignments(f, q, args[0])
            form = trim(_txt(args[0]).lstrip("&"), 50)
            sets = [f"{c} = {v}" for c, v in pairs] if pairs is not None else ["«" + form + " columns» = «" + form + "»"]
            if q.conflict and q.kind == "insert":
                q.conflict += " SET " + ", ".join(sets)
            else:
                q.sets.extend(sets)
        elif name == "on_conflict" and args:
            cols = self.expr(f, args[0], True)
            q.conflict = "ON CONFLICT (" + (re.sub(r"\b[\w.]+\.", "", cols) if cols else _ph(args[0])) + ")"
        elif name == "on_conflict_do_nothing":
            q.conflict = "ON CONFLICT DO NOTHING"
        elif name == "do_nothing":
            q.conflict += " DO NOTHING"
        elif name == "do_update":
            q.conflict += " DO UPDATE"
        elif name in ("on",):
            pass
        else:
            q.unknown.append(name)
            q.tail.append(_ph("." + name + "(" + ", ".join(_txt(a) for a in args) + ")"))

    def _value_model(self, ident: Node) -> str | None:
        """The table of a model value (`&self`, a typed parameter or local): `update(&user)` targets its row."""
        name = _txt(ident)
        tname = ""
        if name == "self":
            n = ident.parent
            while n is not None and n.type != "impl_item":
                n = n.parent
            tname = _txt(n.child_by_field_name("type")) if n is not None else ""
        else:
            fn = ident.parent
            while fn is not None and fn.type != "function_item":
                fn = fn.parent
            if fn is None:
                return None
            before = fn.text[: max(0, ident.start_byte - fn.start_byte)].decode("utf-8", "replace")
            m = None
            for m in re.finditer(r"\b(?:let\s+(?:mut\s+)?)?" + re.escape(name) + r"\s*:\s*&?\s*(?:mut\s+)?(?:'\w+\s+)?([A-Z]\w*)", before):
                pass
            tname = m.group(1) if m else ""
        tname = re.sub(r"<.*", "", tname).split("::")[-1].strip()
        if not tname:
            return None
        table = self.d_models().get(tname)
        if table is None:
            snake = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", tname).lower()
            table = next((c for c in (snake + "s", snake) if c in self.s.tables), None)
        return table

    def _model_table(self, f: File, arg: Node) -> str | None:
        """`Model::as_select()` / `Self::as_select()`: the table the model struct is declared for."""
        text = re.sub(r"\s+", "", _txt(arg))
        m = re.fullmatch(r"(?:[\w:]+::)?(\w+)::as_(?:select|returning)\(\)", text)
        if m is None:
            return None
        name = m.group(1)
        if name == "Self":
            n = arg.parent
            while n is not None and n.type != "impl_item":
                n = n.parent
            name = re.sub(r"<.*", "", _txt(n.child_by_field_name("type"))).split("::")[-1] if n is not None else ""
        table = self.d_models().get(name)
        if table is None and name:
            snake = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).lower()
            table = next((c for c in (snake + "s", snake) if c in self.s.tables), None)
        return table

    def d_models(self) -> dict[str, str]:
        models = getattr(self, "_models", None)
        if models is None:
            models = {}
            pat = re.compile(rb"table_name\s*=\s*([\w:]+)[^\]]*\)\s*\]\s*(?:#\[[^\]]*\]\s*|///[^\n]*\n\s*)*(?:pub(?:\([^)]*\))?\s+)?struct\s+(\w+)")
            for rs in self.ctx.files.values():
                if b"table_name" not in rs.src:
                    continue
                for m in pat.finditer(rs.src):
                    table = m.group(1).decode().split("::")[-1]
                    if table in self.s.tables:
                        models.setdefault(m.group(2).decode(), table)
            self._models = models
        return models

    def _num(self, node: Node) -> str:
        node = self.strip(node)
        return _txt(node) if node is not None and node.type == "integer_literal" else "?"

    def _join(self, f: File, q: Query, kw: str, arg: Node, depth: int = 0, against: str = "") -> None:
        arg = self.strip(arg)
        if arg is None:
            return
        root, steps = self.unroll(arg)
        r = self.root_of(f, root)
        if r is not None and r[0] == "fn" and depth < HELPER_DEPTH:
            h = self.helper(f, r[1])
            if h is not None:
                self._join(h[0], q, kw, h[1], depth + 1, against)
                return
        if root is not None and root.type == "identifier" and r is None:
            # a local bound to a join helper: `let j: my_join = my_join(x);`
            decl = self._local(root)
            if decl is not None and depth < HELPER_DEPTH:
                self._join(f, q, kw, decl, depth + 1, against)
                return
        if r is None or r[0] not in ("table", "alias"):
            q.joins.append(f"{kw} {_ph(arg)} ON TRUE")
            q.runtime = True
            return
        table = r[1] if r[0] == "table" else self.s.aliases.get(r[1], "")
        if table not in self.s.tables:
            q.joins.append(f"{kw} {_ph(arg)} ON TRUE")
            return
        sql = self.s.tables[table]["sql"] + (f" AS {r[1]}" if r[0] == "alias" else "")
        on = ""
        nested: list[tuple[str, Node]] = []
        for name, args, _n in steps:
            if name == "on" and args:
                on = self.expr(f, args[0]) or _ph(args[0])
            elif name in ("inner_join", "left_join", "left_outer_join") and args:
                nested.append(("INNER JOIN" if name == "inner_join" else "LEFT JOIN", args[0]))
        if not on:
            on = self._joinable(q, table, against or q.root)
        q.joins.append(f"{kw} {sql} ON {on}")
        q.tables.append(table)
        for nkw, narg in nested:
            self._join(f, q, nkw, narg, depth + 1, table)

    def _joinable(self, q: Query, table: str, against: str) -> str:
        t = self.s.tables
        for other in ([against] if against in t else []):
            fk = self.s.joins.get((table, other))
            if fk and len(t[other]["pk"]) == 1:
                return f"{self.col(table, fk)} = {self.col(other, t[other]['pk'][0])}"
            fk = self.s.joins.get((other, table))
            if fk and len(t[table]["pk"]) == 1:
                return f"{self.col(other, fk)} = {self.col(table, t[table]['pk'][0])}"
        q.runtime = True
        return "«join condition»"

    @staticmethod
    def _local(ident: Node) -> Node | None:
        name = _txt(ident)
        n = ident.parent
        while n is not None and n.type != "function_item":
            if n.type == "block":
                for c in n.named_children:
                    if c.start_byte >= ident.start_byte:
                        break
                    if c.type == "let_declaration":
                        pat = c.child_by_field_name("pattern")
                        if pat is not None and _txt(pat).replace("mut ", "").strip() == name:
                            return c.child_by_field_name("value")
            n = n.parent
        return None

    def sql(self, q: Query) -> str:
        t = self.s.tables
        if q.kind == "select":
            if q.count:
                cols = "COUNT(*)"
            elif q.select:
                cols = ", ".join(q.select)
            else:
                names = [x for x in q.tables if x in t]
                total = sum(len(t[x]["columns"]) for x in names)
                if names and total <= MAX_SELECT_COLUMNS and " AS " not in q.from_sql:
                    cols = ", ".join(self.col(x, c) for x in dict.fromkeys(names) for c in t[x]["columns"])
                else:
                    cols = ", ".join(f"{t[x]['sql']}.*" for x in dict.fromkeys(names)) or "*"
            out = f"SELECT {q.distinct}{cols}"
            if q.from_sql:
                out += f" FROM {q.from_sql}"
            out += "".join(" " + j for j in q.joins)
            if q.where:
                out += " WHERE " + " AND ".join(q.where)
            if q.group:
                out += " GROUP BY " + ", ".join(q.group)
            if q.having:
                out += " HAVING " + " AND ".join(q.having)
            if q.order:
                out += " ORDER BY " + ", ".join(q.order)
            if q.limit:
                out += " LIMIT " + q.limit
            if q.offset:
                out += " OFFSET " + q.offset
            return out + "".join(" " + x for x in q.tail)
        table = t[q.root]["sql"]
        if q.kind == "insert":
            out = f"INSERT INTO {table}"
            if q.columns:
                out += " (" + ", ".join(q.columns) + ") VALUES (" + ", ".join(q.values) + ")"
            elif "DEFAULT VALUES" in q.tail:
                out += " DEFAULT VALUES"
            else:
                out += " («columns») VALUES («values»)"
            if q.conflict:
                out += " " + q.conflict
        elif q.kind == "update":
            out = f"UPDATE {table} SET " + (", ".join(q.sets) if q.sets else "«columns» = «values»")
            if q.where:
                out += " WHERE " + " AND ".join(q.where)
        else:
            out = f"DELETE FROM {table}"
            if q.where:
                out += " WHERE " + " AND ".join(q.where)
        if q.returning:
            out += " RETURNING " + ", ".join(q.returning)
        elif q.executor in ("get_result", "get_results", "first", "load") and q.kind != "select":
            out += " RETURNING " + ", ".join(self.col(q.root, c) for c in t[q.root]["columns"])
        return out + "".join(" " + x for x in q.tail if x != "DEFAULT VALUES" and q.kind != "select")


def _conditional(node: Node, anchor: Node) -> bool:
    n = node.parent
    while n is not None and n.type != "function_item":
        if n.type in ("if_expression", "match_expression", "match_arm", "for_expression", "while_expression", "loop_expression"):
            if not (n.start_byte <= anchor.start_byte and anchor.end_byte <= n.end_byte):
                return True
        n = n.parent
    return False


def _calls(root: Node):
    stack = [root]
    while stack:
        n = stack.pop()
        if n.type == "call_expression":
            yield n
        stack.extend(n.children)


def _outermost(node: Node) -> Node:
    """The top of the method chain a call belongs to."""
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


def diesel_sites(ctx, schema: Schema) -> list[RawSite]:
    out: list[RawSite] = []
    d = Diesel(ctx, schema)
    for rs in ctx.files.values():
        if b"diesel" not in rs.src and not (b"::table" in rs.src or b"insert_into" in rs.src):
            continue
        uses_diesel = "diesel" in rs.crates or "diesel_async" in rs.crates or b"diesel" in rs.src
        f = d.file(rs)
        seen: set[int] = set()
        file_test = ctx.is_test_file(rs.rel)
        for call in _calls(rs.root):
            top = _outermost(call)
            if top.id in seen:
                continue
            seen.add(top.id)
            root, steps = d.unroll(top)
            if not steps and (root is None or root.type != "call_expression"):
                continue
            names = [s[0] for s in steps]
            has_exec = any(n in EXECUTORS for n in names)
            r = d.root_of(f, root)
            is_var = root is not None and root.type == "identifier" and r is None
            if r is None and not is_var:
                continue
            if r is not None and r[0] == "fn" and not has_exec:
                continue
            if is_var:
                continue                 # handled from the `let` that starts the query
            if r is not None and r[0] in ("table", "alias") and not any(n in QUERY_STEPS or n in EXECUTORS for n in names):
                continue                 # a join target or a column expression, not a statement
            test = file_test or rs.is_test_node(top)
            # a chain used inside another statement (a subquery, a join target, an update target)
            holder = top.parent
            inner = False
            while holder is not None and holder.type not in ("function_item", "block", "let_declaration", "expression_statement"):
                if holder.type == "arguments":
                    inner = True
                    break
                holder = holder.parent
            if inner and not (r is not None and r[0] == "dml") and not has_exec:
                continue
            if r is not None and r[0] == "fn" and (d.call_parts(r[1]) or (None, ""))[1] not in ("belonging_to", "query"):
                h = d.helper(f, r[1])
                if h is None or d.chain_root(h[0], h[1]) is None:
                    continue             # not a query helper: some other call that ends in .first() / .execute()
            if r is not None and r[0] == "dml" and r[1] == "select" and not uses_diesel:
                continue
            # the query kept in a variable and extended later
            later: list[tuple[str, list[Node], Node, bool]] = []
            wrapper = ""
            let = top.parent
            while let is not None and let.type in ("await_expression", "try_expression", "parenthesized_expression"):
                let = let.parent
            var = ""
            if not has_exec and let is not None and let.type == "let_declaration":
                pat = let.child_by_field_name("pattern")
                var = _txt(pat).replace("mut ", "").strip() if pat is not None else ""
                if not re.fullmatch(r"[a-z_]\w*", var):
                    var = ""
            if var:
                fn = rs._enclosing(top, ("function_item",))
                names = {var}                # the variable, and the variables a wrapper's result is kept in
                tops: dict[int, Node] = {}
                if fn is not None:
                    for c2 in _calls(fn):
                        if c2.start_byte > top.end_byte:
                            t2 = _outermost(c2)
                            tops.setdefault(t2.id, t2)
                for t2 in sorted(tops.values(), key=lambda n: n.start_byte):
                    root2, steps2 = d.unroll(t2)
                    if root2 is None:
                        continue
                    if root2.type == "call_expression":
                        # through a wrapper: paginate(query, ..).load(conn), Commented::new(query).load(conn),
                        # or `let paged = Self::paginate(query, ..).then_order_by(..);` and `paged.load(conn)`
                        wparts = d.call_parts(root2)
                        wargs = [d.strip(a) for a in (wparts[2] if wparts else [])]
                        if not any(a is not None and a.type == "identifier" and _txt(a) in names for a in wargs):
                            continue
                        if wparts is not None and wparts[1] in ("delete", "update", "insert_into", "select", "exists", "not"):
                            continue         # the variable is the target or a subquery of another statement
                        executed = any(s[0] in EXECUTORS for s in steps2)
                        holder2 = t2.parent
                        while holder2 is not None and holder2.type in ("await_expression", "try_expression", "parenthesized_expression"):
                            holder2 = holder2.parent
                        kept = ""
                        if not executed and holder2 is not None and holder2.type == "let_declaration":
                            pat2 = holder2.child_by_field_name("pattern")
                            kept = _txt(pat2).replace("mut ", "").strip() if pat2 is not None else ""
                        if not executed and not re.fullmatch(r"[a-z_]\w*", kept or ""):
                            continue
                        wrapper = _txt(root2.child_by_field_name("function"))
                        if kept:
                            names.add(kept)
                        for nm, a, n in steps2:
                            later.append((nm, a, n, False))
                        continue
                    if root2.type != "identifier" or _txt(root2) not in names or not steps2:
                        continue
                    cond = _conditional(t2, top)
                    for nm, a, n in steps2:
                        later.append((nm, a, n, cond and nm not in EXECUTORS))
                has_exec = any(nm in EXECUTORS for nm, _a, _n, _c in later)
            if not has_exec:
                if var:
                    fn = rs._enclosing(top, ("function_item",))
                    after = fn.text[top.end_byte - fn.start_byte:].decode("utf-8", "replace") if fn is not None else ""
                    if re.search(r"\b(?:delete|update|insert_into|select|exists|not_exists|eq_any|ne_all|values|filter|or_filter|"
                                 r"inner_join|left_join|union|union_all|any|not)\s*\(\s*&?" + re.escape(var) + r"\b", after):
                        continue         # a subquery or a target of another Diesel statement, which is reported
                tail_of = top.parent
                while tail_of is not None and tail_of.type in ("return_expression", "expression_statement", "parenthesized_expression"):
                    tail_of = tail_of.parent
                if tail_of is not None and tail_of.type == "block" and tail_of.parent is not None and tail_of.parent.type == "function_item" \
                        and tail_of.named_children and tail_of.named_children[-1].end_byte >= top.end_byte and not var:
                    continue             # a helper that returns the query: counted at the caller that runs it
                if r is not None and r[0] in ("table", "alias", "dml") and steps and not inner:
                    STATS.seen("diesel", test)
                    STATS.miss("diesel", "query built here and executed elsewhere (returned or passed on)", rs.rel, top.start_point[0] + 1, test)
                continue
            STATS.seen("diesel", test)
            q = Query()
            try:
                d.depth = 0
                d.start(f, q, root)
                for nm, a, n in steps:
                    d.step(f, q, nm, a, n, False)
                for nm, a, n, cond in later:
                    d.step(f, q, nm, a, n, cond)
                sql = d.sql(q)
            except Skip as exc:
                STATS.miss("diesel", str(exc), rs.rel, top.start_point[0] + 1, test)
                continue
            except (RecursionError, KeyError):
                STATS.miss("diesel", "expression not understood", rs.rel, top.start_point[0] + 1, test)
                continue
            notes = []
            conf = "high"
            if q.unknown:
                notes.append("methods this reader does not know are kept as run-time parts: " + ", ".join(dict.fromkeys(q.unknown)))
                conf = "medium"
            if "«" in sql and conf == "high":
                conf = "medium"
            if wrapper:
                notes.append(f"executed through {wrapper}(...), which may add to the statement")
                conf = "medium" if conf == "high" else conf
            if q.runtime:
                notes.append("a join target or join condition is decided elsewhere")
                conf = "low" if conf != "high" else "medium"
            s = RawSite(
                file=rs.rel, line=top.start_point[0] + 1, end_line=top.end_point[0] + 1, language="rust", kind="call",
                sink="diesel." + (q.executor or "query"), symbol=rs.symbol(top), sql=sql, resolution="orm", expr=trim(_txt(top)),
                in_loop=rs.in_loop(top), engine_hint="", is_test=test, known_sink=True)
            s.orm = {"library": "diesel", "model_or_table": schema.tables[q.root]["sql"] if q.root in schema.tables else "",
                     "operation": q.kind if not q.count else "count", "confidence": conf}
            if notes:
                s.orm["notes"] = "; ".join(notes)
            out.append(s)
            STATS.hit("diesel", 1, test)
    return out


SEA_ORM_CALL = re.compile(rb"\b(?:Entity|[A-Z]\w*)::(?:find|find_by_id|insert|insert_many|update|update_many|delete|delete_many|delete_by_id)\s*\(")


def count_sea_orm(ctx) -> None:
    for rs in ctx.files.values():
        if b"sea_orm" not in rs.src:
            continue
        test = ctx.is_test_file(rs.rel)
        for m in SEA_ORM_CALL.finditer(rs.src):
            STATS.seen("sea-orm", test)
            STATS.miss("sea-orm", "SeaORM calls are counted, not translated (no test repository uses them)", rs.rel,
                       rs.src.count(b"\n", 0, m.start()) + 1, test)


def apply_settings(settings: dict | None) -> None:
    global MAX_SELECT_COLUMNS, HELPER_DEPTH
    settings = settings or {}
    MAX_SELECT_COLUMNS = int(settings.get("orm_max_select_columns", DEFAULT_MAX_SELECT_COLUMNS))
    HELPER_DEPTH = int(settings.get("orm_helper_depth", DEFAULT_HELPER_DEPTH))


def extend(root: Path, ctx, sites: list[RawSite]) -> list[RawSite]:
    """Called at the end of rust.extract."""
    STATS.clear()
    TABLES.clear()
    schema = Schema()
    for rs in ctx.files.values():
        if b"table!" in rs.src or b"joinable!" in rs.src or b"alias!" in rs.src:
            try:
                schema.read(rs.rel, rs.src.decode("utf-8", "replace"))
            except Exception:
                continue
    sea_sites: list[RawSite] = []
    try:
        from . import orm_rust_seaorm      # SeaORM entities and calls, translated
        sea_sites, sea_tables = orm_rust_seaorm.run(ctx, STATS)
        TABLES.extend(sea_tables)
        if not sea_tables:
            count_sea_orm(ctx)
    except Exception:
        pass
    sites = sites + sea_sites
    if not schema.tables:
        return sites
    TABLES.extend(schema.orm_tables())
    try:
        return sites + diesel_sites(ctx, schema)
    except RecursionError:
        return sites


def summary_extras() -> dict:
    return STATS.summary()


def tables() -> list:
    out = list(TABLES)
    TABLES.clear()
    return out
