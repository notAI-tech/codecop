"""Kysely builder chains (`db.selectFrom("t").where(...).select(...).execute()`) as SQL sites.

A chain starts at `selectFrom` / `insertInto` / `updateTable` / `deleteFrom` and is read step by step. Steps that
continue it through a variable (`qb = qb.where(...)`) are read too: unconditional ones join the statement,
conditional ones become run-time parts. A builder used as an argument of another chain is its subquery and is
written inside it, not as a site of its own. Expression-builder callbacks are read where they are simple
(`eb("a", "=", v)`, `eb.and([...])`, `eb.or([...])`, `eb.exists(...)`, `eb.ref`, `eb.fn.count`); anything else
is a run-time part.
"""

from __future__ import annotations

import os
import re

from tree_sitter import Node

from . import orm_ts as o
from .orm_ts import mark, mark_node, txt, unwrap
from .orm_ts_schema import climb, spine

NAME = "kysely"
ROOTS = {"selectFrom": "select", "insertInto": "insert", "replaceInto": "insert", "updateTable": "update",
         "deleteFrom": "delete", "mergeInto": "merge"}
TERMINAL = {"execute", "executeTakeFirst", "executeTakeFirstOrThrow", "stream", "compile", "explain"}
NO_OP = {"$castTo", "$narrowType", "$assertType", "$notNull", "$nullable", "as", "clearOrderBy", "$asScalar", "$asTuple",
         "toOperationNode", "withPlugin", "withoutPlugins", "$pickTables", "$omitTables"} | TERMINAL
JOINS = {"innerJoin": "INNER JOIN", "leftJoin": "LEFT JOIN", "rightJoin": "RIGHT JOIN", "fullJoin": "FULL JOIN",
         "crossJoin": "CROSS JOIN", "innerJoinLateral": "INNER JOIN LATERAL", "leftJoinLateral": "LEFT JOIN LATERAL",
         "crossJoinLateral": "CROSS JOIN LATERAL"}
SETS = {"union": "UNION", "unionAll": "UNION ALL", "intersect": "INTERSECT", "intersectAll": "INTERSECT ALL",
        "except": "EXCEPT", "exceptAll": "EXCEPT ALL"}
LOCKS = {"forUpdate": "FOR UPDATE", "forShare": "FOR SHARE", "forNoKeyUpdate": "FOR NO KEY UPDATE", "forKeyShare": "FOR KEY SHARE",
         "skipLocked": "SKIP LOCKED", "noWait": "NOWAIT"}
STAR = "\0*"
PRE = re.compile(rb"\.\s*(?:selectFrom|insertInto|updateTable|deleteFrom|replaceInto|mergeInto)\s*\(")
_IDENT = re.compile(r"^[A-Za-z_][\w$]*(?:\.[A-Za-z_*][\w$]*){0,2}$")
_OPS = {"=", "==", "!=", "<>", ">", ">=", "<", "<=", "in", "not in", "is", "is not", "like", "not like", "ilike", "not ilike",
        "@>", "<@", "&&", "?", "?&", "@@", "~", "~*", "!~", "!~*", "is distinct from", "is not distinct from", "match",
        "regexp", "+", "-", "*", "/", "%", "||", "->", "->>", "between", "not between"}
_FNS = {"count": "COUNT", "sum": "SUM", "avg": "AVG", "min": "MIN", "max": "MAX", "coalesce": "COALESCE",
        "jsonAgg": "JSON_AGG", "toJson": "TO_JSON", "any": "ANY"}


class Library:
    name = NAME

    def __init__(self, ctx, root, files, stats):
        self.ctx, self.stats = ctx, stats
        self.active = True
        self.used = False               # some file or package of the repository names Kysely
        self.maybe: list[str] = []      # files with builder calls in packages that do not name it themselves
        self.camel = False              # CamelCasePlugin: names are written camelCase and sent snake_case
        self.columns: dict[str, list[tuple[str, list[str]]]] = {}       # table -> [(defining file, columns)]
        from .orm_ts_schema import KyselySchema
        self._schema = KyselySchema()

    def wants(self, rel: str, src: bytes, deps) -> bool:
        if b"CamelCasePlugin" in src and b"kysely" in src:
            self.camel = True
        if self._schema.wants(src):
            try:
                self._schema.add(rel, src)
            except Exception:
                pass
        if not PRE.search(src):
            return False
        if "kysely" in deps or b"kysely" in src or b"Kysely" in src:
            self.used = True
            return True
        self.maybe.append(rel)          # the method names are Kysely's own: taken once the repository is seen to use it
        return False

    def prepare(self, wanted) -> None:
        if self.used:
            for rel in self.maybe:
                wanted.setdefault(rel, set()).add(NAME)
        for t in self._schema.tables():
            self.columns.setdefault(t.name, []).append((t.defined_at[0].rsplit(":", 1)[0], [c["name"] for c in t.columns]))
        prisma = getattr(self.ctx, "orm_prisma_schemas", None) or []
        for schema in prisma:           # Kysely types generated from a Prisma schema (prisma-kysely)
            for m in schema.models.values():
                self.columns.setdefault(m.table, []).append((schema.base + "/", [f.column for f in m.scalars()]))

    def columns_of(self, rel: str, table: str) -> list[str] | None:
        cands = self.columns.get(table)
        if not cands:
            return None
        if len(cands) == 1 or len({tuple(c) for _, c in cands}) == 1:
            return cands[0][1]
        a = rel.split("/")
        scored = sorted(((next((i for i, (x, y) in enumerate(zip(a, d.split("/"))) if x != y), min(len(a), len(d.split("/")))), cols)
                         for d, cols in cands), key=lambda s: -s[0])
        return scored[0][1] if scored[0][0] > scored[1][0] else None

    def sites(self, f) -> list:
        roots = []
        for call in f.calls:
            fn = unwrap(call.child_by_field_name("function"))
            if fn is None or fn.type != "member_expression" or txt(fn.child_by_field_name("property")) not in ROOTS:
                continue
            args = call.child_by_field_name("arguments")
            if args is None or args.type != "arguments":
                continue
            roots.append((call, climb(call)))
        out = []
        consumed: set[int] = set()
        results = {}
        # outermost chains first, so that a builder used inside another is written there
        for call, top in sorted(roots, key=lambda r: (r[0].start_byte, -(r[1].end_byte - r[1].start_byte))):
            self.stats.see(NAME, f.test)
            if call.id in consumed:
                self.stats.ok(NAME, f.test, 0)
                continue
            line = call.start_point[0] + 1
            q = Chain(self, f, call, top, consumed)
            try:
                sql = q.statement()
            except Skip as e:
                self.stats.miss(NAME, f.test, str(e), f.rel, line)
                continue
            except Exception as e:
                if os.environ.get("CODECOP_ORM_DEBUG"):
                    raise
                self.stats.miss(NAME, f.test, f"internal error ({type(e).__name__})", f.rel, line)
                continue
            results[call.id] = (q, sql, call, top)
        for cid, (q, sql, call, top) in results.items():
            if cid in consumed:         # became the subquery of a chain read after it
                self.stats.ok(NAME, f.test, 0)
                continue
            self.stats.ok(NAME, f.test, 1)
            out.append(o.make_site(f, top, txt(call.child_by_field_name("function")), q.engine, sql, top, library=NAME,
                                   table=q.main_table, operation=q.kind, confidence=o.CONFIDENCE[q.level], notes=q.notes))
        return out


class Skip(Exception):
    """The call cannot be translated; the message is the reason that is counted."""


class Chain:
    def __init__(self, lib: Library, f, root: Node, top: Node, consumed: set[int], parent: "Chain | None" = None):
        self.lib, self.f, self.root, self.top, self.consumed = lib, f, root, top, consumed
        self.engine = parent.engine if parent is not None else o.engine_of_builder(f)
        self.notes: list[str] = parent.notes if parent is not None else []
        self.parent = parent
        self._level = 2
        self.kind = ROOTS[txt(unwrap(root.child_by_field_name("function")).child_by_field_name("property"))]
        self.main_table = ""
        self.alias = ""
        self.extra: list = []           # steps added where a held builder is used
        self.depth = parent.depth + 1 if parent is not None else 0
        self.anchor: Node = parent.anchor if parent is not None else root     # where names are looked up from

    @property
    def level(self) -> int:
        return self._level

    def lower(self, level: int, note: str) -> None:
        top = self
        while top.parent is not None:
            top = top.parent
        top._level = min(top._level, level)
        if note not in self.notes:
            self.notes.append(note)

    # -- names -------------------------------------------------------------------------
    def name(self, text: str) -> str:
        if self.lib.camel:
            text = ".".join(p if p == "*" else re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", p).lower() for p in text.split("."))
        return o.qname(self.engine, text)

    def ident(self, text: str, table: bool = False) -> str | None:
        """`a.b as c` / `t as a` -> quoted SQL; None when the text is not a plain reference."""
        text = text.strip()
        m = re.match(r"^(.+?)\s+as\s+([A-Za-z_][\w$]*)$", text, re.I)
        alias = ""
        if m:
            text, alias = m.group(1).strip(), m.group(2)
        direction = ""
        dm = re.match(r"^(.+?)\s+(asc|desc)$", text, re.I)
        if dm and not table:
            text, direction = dm.group(1), " " + dm.group(2).upper()
        if not _IDENT.match(text):
            return None
        return self.name(text) + direction + (f" AS {o.quote(self.engine, alias)}" if alias else "")

    def ref(self, node: Node | None) -> str:
        """A column (or table) reference argument."""
        node = unwrap(node)
        s = o.string_value(node)
        if s is not None:
            return self.ident(s) or mark(s)
        return self.val(node, ref=True)

    # -- values and expressions ------------------------------------------------------------
    def sub(self, node: Node | None) -> tuple[str, str] | None:
        """(SQL, alias) of a builder chain used as a value (a subquery), or None when the node is not one."""
        node = unwrap(node)
        if node is None or node.type != "call_expression":
            return None
        base, steps = spine(node)
        for name, _args, call in steps:
            if name in ROOTS:
                q = Chain(self.lib, self.f, call, node, self.consumed, parent=self)
                sql = q.statement(follow=False)
                self.consumed.add(call.id)
                return sql, q.alias
        return self.held(base, steps)

    def held(self, base: Node | None, steps: list) -> tuple[str, str] | None:
        """A builder held in a variable and used here (`sub`, `sub.where(...).as("x")`): the chain that built it,
        with the steps added here."""
        if base is None or base.type != "identifier" or self.depth > o.SETTINGS["orm_max_object_depth"]:
            return None
        try:
            decl = self.f._decl(txt(base), self.anchor)
        except Exception:
            decl = None
        if decl is None or decl[2] or decl[0].type != "variable_declarator":
            return None
        value = unwrap(decl[0].child_by_field_name("value"))
        if value is None or value.type != "call_expression" or value.start_byte <= self.anchor.start_byte <= value.end_byte:
            return None
        _b, vsteps = spine(value)
        for name, _args, call in vsteps:
            if name in ROOTS:
                q = Chain(self.lib, self.f, call, value, self.consumed, parent=self)
                q.extra = list(steps)
                sql = q.statement(follow=False)
                return sql, q.alias
        return None

    def template(self, node: Node) -> str | None:
        """A sql`...` fragment through the raw-SQL resolver."""
        try:
            res = self.f.resolve(node, self.root, 0)
        except Exception:
            res = None
        return res.text.strip() if res is not None and res.text.strip() else None

    def val(self, node: Node | None, ref: bool = False) -> str:
        node = unwrap(node)
        if node is None:
            return mark("?")
        lit = o.literal(node)
        if lit is not None:
            return lit
        t = node.type
        if t in ("arrow_function", "function_expression"):
            body = o.callback_body(node)
            return self.val(body, ref) if body is not None else mark_node(node)
        if t == "array":
            return "(" + o.in_list(node) + ")"
        if t == "call_expression":
            fnode = unwrap(node.child_by_field_name("function"))
            args_node = node.child_by_field_name("arguments")
            if args_node is not None and args_node.type == "template_string":
                return self.template(node) or mark_node(node)
            got = self.sub(node)
            if got is not None:
                return f"({got[0]})" + (f" AS {o.quote(self.engine, got[1])}" if got[1] else "")
            args = [a for a in args_node.named_children if a.type != "comment"] if args_node is not None else []
            base, steps = spine(node)
            names = [s[0] for s in steps]
            alias = ""
            if names and names[-1] == "as" and steps[-1][1]:
                a = o.string_value(steps[-1][1][0])
                alias = f" AS {o.quote(self.engine, a)}" if a else ""
                steps, names = steps[:-1], names[:-1]
                if not steps and base is not None and base.type == "identifier":
                    got = self.held(base, [])
                    if got is not None:
                        return f"({got[0]})" + alias
                return self.val(steps[-1][2] if steps else base) + alias
            if fnode is not None and fnode.type == "identifier" and txt(fnode) in ("jsonArrayFrom", "jsonObjectFrom") and len(args) == 1:
                inner = self.sub(args[0])           # kysely/helpers: a correlated subquery folded into one JSON value
                if inner is not None:
                    if txt(fnode) == "jsonArrayFrom":
                        return f"(SELECT COALESCE(JSON_AGG(agg), '[]') FROM ({inner[0]}) AS agg)"
                    return f"(SELECT TO_JSON(obj) FROM ({inner[0]}) AS obj)"
            if fnode is not None and fnode.type == "identifier" and len(args) == 3:       # eb("a", "=", v)
                return self.binary(args)
            if fnode is not None and fnode.type == "identifier" and txt(fnode) in ("ref", "dynamicRef") and len(args) == 1 \
                    and o.string_value(args[0]) is not None:
                return self.ident(o.string_value(args[0])) or mark_node(node)
            if not names:
                return mark_node(node)
            last, largs = names[-1], steps[-1][1]
            if last in ("ref", "table", "id") and largs and o.string_value(largs[0]) is not None:
                return self.ident(o.string_value(largs[0])) or mark_node(node)
            if last in ("val", "lit", "value") and largs:
                return o.value(largs[0])
            if last in ("and", "or") and largs:
                items = o.array_items(largs[0])
                if items is not None:
                    parts = [self.cond(i) for i in items]
                    return "(" + f" {last.upper()} ".join(parts) + ")" if parts else ("TRUE" if last == "and" else "FALSE")
                return mark_node(node)
            if last == "not" and largs:
                return f"NOT ({self.cond(largs[0])})"
            if last == "exists" and largs:
                inner = self.val(largs[0])
                return f"EXISTS {inner}" if inner.startswith("(") else f"EXISTS ({inner})"
            if last in ("eb", "cmpr", "bxp") and len(largs) == 3:
                return self.binary(largs)
            if last == "countAll" and not largs:
                return "COUNT(*)"
            holder = txt(unwrap(steps[-1][2].child_by_field_name("function")).child_by_field_name("object"))
            if last in _FNS and largs and re.search(r"(?:^|\.)fn$", holder):
                return f"{_FNS[last]}({', '.join(self.ref(a) for a in largs)})"
            if last == "distinct" and len(steps) >= 2:        # fn.count("x").distinct()
                inner = self.val(steps[-2][2])
                return re.sub(r"^(\w+)\(", r"\1(DISTINCT ", inner, count=1)
            return mark_node(node)
        if t == "template_string" and node.parent is not None and node.parent.type == "call_expression":
            return self.template(node.parent) or mark_node(node)
        if t == "identifier":
            got = self.held(node, [])
            if got is not None:
                return f"({got[0]})"
            frag = self.fragment(node)
            if frag:
                return frag
        if t == "binary_expression":        # sql<T>`...`: the grammar reads `sql < T > template`
            typed = self.typed_template(node)
            if typed:
                return typed
        return mark_node(node)

    def fragment(self, node: Node) -> str | None:
        """A name bound to a sql`...` fragment."""
        try:
            res = self.f.resolve(node, self.root, 0)
        except Exception:
            res = None
        return res.text.strip() if res is not None and res.frag and res.text.strip() else None

    def typed_template(self, node: Node) -> str | None:
        got = o.typed_template(self.f, node)
        return got[0] + (f" AS {o.quote(self.engine, got[1])}" if got[1] else "") if got else None

    def binary(self, args: list[Node]) -> str:
        left = self.ref(args[0])
        op_text = o.string_value(args[1])
        if op_text is None or op_text.lower() not in _OPS:
            return f"{left} {mark_node(args[1])} {mark('…')}" if op_text is None else mark(" ".join(txt(a) for a in args))
        op = op_text.upper() if op_text[0].isalpha() else {"==": "=", "!=": "<>"}.get(op_text, op_text)
        right_node = unwrap(args[2])
        if op in ("IN", "NOT IN"):
            got = self.sub(right_node)
            if got is not None:
                return f"{left} {op} ({got[0]})"
            if right_node is not None and right_node.type in ("arrow_function", "function_expression"):
                inner = self.val(right_node)
                return f"{left} {op} {inner if inner.startswith('(') else '(' + inner + ')'}"
            if right_node is not None and right_node.type == "call_expression" and \
                    right_node.child_by_field_name("arguments").type == "template_string":
                inner = self.val(right_node)
                return f"{left} {op} {inner if inner.startswith('(') else '(' + inner + ')'}"
            return f"{left} {op} ({o.in_list(right_node)})"
        return f"{left} {op} {self.val(right_node)}"

    def cond(self, node: Node | None) -> str:
        """A boolean expression argument (of where / having / on)."""
        node = unwrap(node)
        if node is None:
            return mark("?")
        if node.type in ("arrow_function", "function_expression"):
            body = o.callback_body(node)
            return self.cond(body) if body is not None else mark_node(node)
        return self.val(node)

    def predicate(self, args: list[Node], ref_right: bool = False) -> str:
        if len(args) == 3:
            if ref_right:
                op = o.string_value(args[1]) or "="
                return f"{self.ref(args[0])} {op.upper() if op[0].isalpha() else op} {self.ref(args[2])}"
            return self.binary(args)
        if len(args) == 1:
            return self.cond(args[0])
        return mark(", ".join(txt(a) for a in args))

    # -- tables ------------------------------------------------------------------------
    def table_ref(self, node: Node | None) -> list[str]:
        node = unwrap(node)
        items = o.array_items(node)
        out = []
        for it in (items if items is not None else [node]):
            s = o.string_value(it)
            if s is not None:
                got = self.ident(s, table=True)
                if got is None:
                    raise Skip("table name is not a plain identifier")
                if not self.main_table:
                    self.main_table = re.split(r"\s+as\s+", s.strip(), flags=re.I)[0]
                out.append(got)
                continue
            uit = unwrap(it)
            got = self.sub(uit) if uit is not None else None
            if got is None and uit is not None and uit.type in ("arrow_function", "function_expression"):
                body = o.callback_body(uit)
                got = self.sub(body) if body is not None else None
            if got is not None:
                out.append(f"({got[0]})" + (f" AS {o.quote(self.engine, got[1])}" if got[1] else ""))
                if not self.main_table:
                    self.main_table = "(subquery)"
                continue
            # an alias on a builder held in a variable: `queryUnion.as("u")`
            base, steps = spine(uit)
            if steps and steps[-1][0] == "as" and steps[-1][1] and o.string_value(steps[-1][1][0]) and uit is not None:
                alias = o.string_value(steps[-1][1][0])
                inner = unwrap(unwrap(uit.child_by_field_name("function")).child_by_field_name("object"))
                setop = self._set_variable(inner)
                out.append(f"({setop or 'SELECT * FROM ' + mark_node(inner)}) AS {o.quote(self.engine, alias)}")
                if not self.main_table:
                    self.main_table = "(subquery)"
                self.lower(1, f"reads from a builder held in `{o.trim(txt(inner), 40)}`: its tables are in the sites that build it")
                continue
            raise Skip("table chosen at run time")
        return out

    def _set_variable(self, node: Node | None) -> str | None:
        """`const u = queries.reduce((acc, q) => acc.union(q))`: a UNION of builders collected at run time."""
        if node is None or node.type != "identifier":
            return None
        try:
            decl = self.f._decl(txt(node), self.anchor)
        except Exception:
            decl = None
        if decl is None:
            return None
        text = txt(decl[0])
        m = re.search(r"\.(unionAll|union|intersect|except)\(", text)
        if not m:
            return None
        src = re.search(r"=\s*([\w$.]+)\.reduce\(", text)
        each = mark("each of " + (src.group(1) if src else txt(node)))
        return f"SELECT * FROM {each} {SETS[m.group(1)]} SELECT * FROM {mark('…the next of ' + (src.group(1) if src else txt(node)))}"

    def select_list(self, args: list[Node], out: list[str]) -> None:
        for a in args:
            a = unwrap(a)
            if a is not None and a.type in ("arrow_function", "function_expression"):
                a = o.callback_body(a)
                if a is None:
                    out.append(mark("select callback"))
                    continue
            items = o.array_items(a)
            if items is None and a is not None and a.type == "array":
                out.append(mark_node(a))
                continue
            for it in (items if items is not None else [a]):
                s = o.string_value(it)
                if s is not None:
                    out.append(self.ident(s) or mark(s))
                else:
                    out.append(self.val(it))

    def star(self, table: str | None, froms: list[str]) -> list[str]:
        """`selectAll()`: the table's columns when its definition is known, else `*`."""
        names = [table] if table else ([self.main_table] if len(froms) == 1 and self.main_table and self.main_table != "(subquery)" else [])
        if len(names) == 1 and names[0]:
            cols = self.lib.columns_of(self.f.rel, names[0].split(".")[-1])
            if cols:
                prefix = names[0] if table else ""
                return [self.name(f"{prefix}.{c}" if prefix else c) for c in cols]
        return [self.name(table) + ".*" if table else "*"]

    # -- the statement -------------------------------------------------------------------
    def steps_after_root(self, follow: bool) -> tuple[list, list[Node], list[tuple[str, list[Node], Node]]]:
        base, steps = spine(self.top)
        idx = next(i for i, s in enumerate(steps) if s[2].id == self.root.id)
        pre, root_args, post = steps[:idx], steps[idx][1], steps[idx + 1:]
        self.conditional: list[tuple[str, list[Node], Node]] = []
        self.executed = any(s[0] in TERMINAL for s in post)
        if follow:
            post = post + self.continued()
        post = post + self.extra
        return pre, root_args, post

    def continued(self) -> list:
        """Steps added through the variable the chain is assigned to: `qb = qb.where(...)`."""
        p = self.top.parent
        while p is not None and p.type in o.UNWRAP:
            p = p.parent
        if p is None:
            return []
        if p.type == "variable_declarator":
            name_node = p.child_by_field_name("name")
        elif p.type == "assignment_expression":
            name_node = p.child_by_field_name("left")
        else:
            return []
        if name_node is None or name_node.type != "identifier":
            return []
        var = txt(name_node)
        scope = p.parent
        while scope is not None and scope.type not in o.FUNC_TYPES and scope.type != "program":
            scope = scope.parent
        if scope is None:
            return []
        home = p.parent
        while home is not None and home.type not in ("statement_block", "program"):
            home = home.parent
        more: list = []
        uses = []
        budget = o.SETTINGS["orm_max_chain_statements"] * 200
        stack = [scope]
        while stack and budget > 0:
            n = stack.pop()
            budget -= 1
            if n.end_byte <= self.top.end_byte:
                continue
            if n is not scope and n.type in o.FUNC_TYPES:
                continue
            if n.type == "call_expression" and n.start_byte > self.top.end_byte:
                base, steps = spine(n)
                if base is not None and base.type == "identifier" and txt(base) == var and steps and climb(n).id == n.id:
                    uses.append((n, steps))
                    continue
            stack.extend(reversed(n.children))
        ends = 0
        for n, steps in sorted(uses, key=lambda u: u[0].start_byte):
            par = n.parent
            while par is not None and par.type in o.UNWRAP:
                par = par.parent
            reassigned = par is not None and par.type == "assignment_expression" and txt(par.child_by_field_name("left")) == var
            terminal = any(s[0] in TERMINAL for s in steps)
            if terminal:
                self.executed = True
            if not reassigned and not terminal:
                continue
            if not reassigned:
                ends += 1
                if ends > 1:            # the builder is finished in several ways: only the shared part is one statement
                    self.notes.append(f"`{var}` is executed more than once with different endings")
                    continue
            # conditional: inside an if / loop that does not hold the declaration
            cond = False
            c = n.parent
            while c is not None and c is not home and c is not scope:
                if c.type in o.CONDITIONAL_TYPES:
                    cond = True
                    break
                c = c.parent
            if cond:
                self.conditional.extend(steps)
            else:
                more.extend(steps)
        return more

    def statement(self, follow: bool = True) -> str:
        pre, root_args, post = self.steps_after_root(follow)
        if not root_args:
            raise Skip("no table argument")
        ctes = []
        for name, args, _call in pre:
            if name in ("with", "withRecursive") and len(args) >= 2:
                cname = o.string_value(args[0])
                body = o.callback_body(args[1])
                got = self.sub(body) if body is not None else None
                label = o.quote(self.engine, cname.split("(")[0]) if cname else mark_node(args[0])
                ctes.append(f"{label} AS ({got[0] if got is not None else 'SELECT ' + mark_node(args[1])})")
            elif name == "withSchema" and args:
                self.notes.append(f"schema set by withSchema({o.norm_expr(txt(args[0]))})")
        froms = self.table_ref(root_args[0])
        if len(root_args) > 1:
            for extra in root_args[1:]:
                froms += self.table_ref(extra)
        cols: list[str] = []
        joins: list[str] = []
        wheres: list[str] = []
        groups: list[str] = []
        havings: list[str] = []
        orders: list[str] = []
        sets: list[str] = []
        values: Node | None = None
        columns_step: list[str] | None = None
        assigns: list[str] = []
        conflict = ""
        returning: list[str] = []
        using: list[str] = []
        limit = offset = ""
        distinct = ""
        locks: list[str] = []
        ignore = False

        def apply(name: str, args: list[Node], call: Node) -> None:
            nonlocal values, conflict, limit, offset, distinct, ignore, columns_step
            if name in NO_OP:
                if name == "as" and args and call.id == post[-1][2].id:
                    self.alias = o.string_value(args[0]) or ""
                return
            if name == "select":
                self.select_list(args, cols)
            elif name == "selectAll":
                t = o.string_value(args[0]) if args else None
                if args and t is None:
                    for it in (o.array_items(args[0]) or []):
                        s = o.string_value(it)
                        cols.extend(self.star(s, froms) if s else [mark_node(it)])
                elif t is None:
                    cols.append(STAR)           # expanded once the joins are known
                else:
                    cols.extend(self.star(t, froms))
            elif name == "distinct":
                distinct = "DISTINCT "
            elif name == "distinctOn":
                tmp: list[str] = []
                self.select_list(args, tmp)
                distinct = f"DISTINCT ON ({', '.join(tmp)}) "
            elif name in ("where", "whereRef", "orWhere", "orWhereRef"):
                p = self.predicate(args, ref_right=name.endswith("Ref"))
                if name.startswith("or") and wheres:
                    wheres[-1] = f"({wheres[-1]} OR {p})"
                else:
                    wheres.append(p)
            elif name in ("having", "havingRef"):
                havings.append(self.predicate(args, ref_right=name.endswith("Ref")))
            elif name in JOINS:
                joins.append(self.join(JOINS[name], args))
            elif name == "groupBy":
                self.select_list(args, groups)
            elif name == "orderBy":
                self.order(args, orders)
            elif name == "limit" and args:
                limit = o.value(args[0])
            elif name == "offset" and args:
                offset = o.value(args[0])
            elif name in SETS and args:
                for a in (o.array_items(args[0]) or [args[0]]):
                    ua = unwrap(a)
                    if ua is not None and ua.type in ("arrow_function", "function_expression"):
                        ua = o.callback_body(ua)
                    got = self.sub(ua)
                    sets.append(f"{SETS[name]} {got[0] if got else 'SELECT * FROM ' + mark_node(ua)}")
            elif name in LOCKS:
                locks.append(LOCKS[name])
            elif name == "values" and args:
                values = args[0]
            elif name == "columns" and args:
                columns_step = [self.ident(s) or mark(s) for s in (o.string_value(i) for i in (o.array_items(args[0]) or [])) if s]
            elif name == "expression" and args:
                values = args[0]
            elif name == "defaultValues":
                values = None
            elif name == "set":
                self.set_step(args, assigns)
            elif name in ("onConflict", "onDuplicateKeyUpdate"):
                conflict = self.on_conflict(name, args)
            elif name == "ignore":
                ignore = True
            elif name in ("returning", "returningAll"):
                if name == "returningAll":
                    returning.extend(self.star(None, froms))
                else:
                    self.select_list(args, returning)
            elif name in ("using", "from") and args:
                for a in args:
                    using.extend(self.table_ref(a))
            elif name == "$if" and len(args) == 2:
                body = o.callback_body(args[1])
                _b, inner = spine(body) if body is not None else (None, [])
                for iname, iargs, icall in inner:
                    conditional(iname, iargs, icall, o.norm_expr(txt(args[0])))
            elif name == "$call" and args:
                self.lower(1, f"the builder passes through {o.trim(o.norm_expr(txt(args[0])), 60)}, which may add to the statement")
            elif name == "modifyEnd" and args:
                locks.append(self.val(args[0]))
            elif name in ("clearSelect", "clearWhere", "clearLimit", "clearOffset"):
                {"clearSelect": cols, "clearWhere": wheres}.get(name, []).clear()
                if name == "clearLimit":
                    limit = ""
                if name == "clearOffset":
                    offset = ""
            else:
                self.lower(1, f"step .{name}() is not translated")

        def conditional(name: str, args: list[Node], call: Node, when: str = "") -> None:
            text = f".{name}({', '.join(o.norm_expr(txt(a)) for a in args)})" + (f" when {when}" if when else "")
            if name in ("where", "whereRef", "orWhere"):
                wheres.append(mark("optional " + text))
            elif name in ("having", "havingRef"):
                havings.append(mark("optional " + text))
            elif name in ("select", "selectAll"):
                cols.append(mark("optional " + text))
            elif name not in NO_OP:
                self.notes.append(f"added under a condition: {o.trim(text, 100)}")

        for name, args, call in post:
            apply(name, args, call)
        for name, args, call in self.conditional:
            conditional(name, args, call)
        if not self.executed and self.parent is None:
            self.lower(1, "the builder is not executed in this expression: it is passed on or used as a subquery elsewhere")

        head = ("WITH " + ", ".join(ctes) + " ") if ctes else ""
        where = (" WHERE " + " AND ".join(wheres)) if wheres else ""
        ret = (" RETURNING " + ", ".join(returning)) if returning else ""
        if STAR in cols:
            at = cols.index(STAR)
            cols[at: at + 1] = self.star(None, froms) if not joins and self.parent is None else ["*"]
            cols = [c for c in cols if c != STAR]
        if self.kind == "select":
            if not cols:
                cols = self.star(None, froms) if self.parent is None else ["*"]
                if self.parent is None:
                    self.notes.append("no column is selected in this expression")
            sql = (f"{head}SELECT {distinct}{', '.join(cols)} FROM {', '.join(froms)}{''.join(' ' + j for j in joins)}{where}"
                   + (" GROUP BY " + ", ".join(groups) if groups else "")
                   + (" HAVING " + " AND ".join(havings) if havings else "")
                   + "".join(" " + s for s in sets)
                   + (" ORDER BY " + ", ".join(orders) if orders else "")
                   + (f" LIMIT {limit}" if limit else "") + (f" OFFSET {offset}" if offset else "")
                   + "".join(" " + lock for lock in locks))
        elif self.kind == "insert":
            target = froms[0]
            uv = unwrap(values)
            got = self.sub(uv) if uv is not None else None
            if uv is not None and got is None and uv.type in ("arrow_function", "function_expression"):
                body = o.callback_body(uv)
                got = self.sub(body) if body is not None else None
                uv = body if got is None and body is not None else uv
            if got is not None:
                body_sql = (f"({', '.join(columns_step)}) " if columns_step else "") + got[0]
            else:
                rows = o.array_items(uv)
                first = rows[0] if rows else uv
                if rows is None and uv is not None and uv.type == "call_expression":       # xs.map((x) => ({...}))
                    a = uv.child_by_field_name("arguments")
                    cb = o.callback_body(a.named_children[0]) if a is not None and a.named_children else None
                    first = cb if cb is not None and cb.type == "object" else uv
                obj = o.as_object(self.f, first, self.root) if first is not None else None
                if obj is not None and (obj.entries or obj.extra):
                    names = [self.name(k) for k, _ in obj.entries] + [mark(e) for e in obj.extra]
                    vals = [self.val(v) for _, v in obj.entries] + [mark(e) for e in obj.extra]
                    body_sql = f"({', '.join(names)}) VALUES ({', '.join(vals)})"
                elif uv is None:
                    body_sql = "DEFAULT VALUES"
                else:
                    body_sql = f"({mark('columns of ' + txt(uv))}) VALUES ({mark_node(uv)})"
            verb = "INSERT IGNORE INTO" if ignore and self.engine == "mysql" else "INSERT INTO"
            sql = f"{head}{verb} {target} {body_sql}{conflict}{ret}"
        elif self.kind == "update":
            if not assigns:
                assigns = [f"{mark('columns')} = {mark('values')}"]
                self.lower(1, "the SET list is built elsewhere")
            sql = (f"{head}UPDATE {froms[0]} SET {', '.join(assigns)}{' FROM ' + ', '.join(using) if using else ''}"
                   f"{''.join(' ' + j for j in joins)}{where}{ret}")
        elif self.kind == "delete":
            sql = (f"{head}DELETE FROM {froms[0]}{' USING ' + ', '.join(using) if using else ''}{''.join(' ' + j for j in joins)}{where}"
                   + (" ORDER BY " + ", ".join(orders) if orders else "") + (f" LIMIT {limit}" if limit else "") + ret)
        else:
            raise Skip("MERGE is not translated")
        return sql

    def join(self, kind: str, args: list[Node]) -> str:
        if not args:
            return f"{kind} {mark('?')}"
        saved = self.main_table
        self.main_table = self.main_table or "(join)"
        try:
            tables = self.table_ref(args[0])
        except Skip:
            tables = [mark_node(args[0])]
        self.main_table = saved
        table = tables[0]
        if len(args) == 3:
            return f"{kind} {table} ON {self.ref(args[1])} = {self.ref(args[2])}"
        if len(args) == 2:
            body = o.callback_body(args[1])
            _b, steps = spine(body) if body is not None else (None, [])
            preds = []
            for name, sargs, _c in steps:
                if name == "onRef" and len(sargs) == 3:
                    preds.append(self.predicate(sargs, ref_right=True))
                elif name == "on":
                    preds.append(self.predicate(sargs))
                elif name == "onTrue":
                    preds.append("TRUE")
            return f"{kind} {table} ON {' AND '.join(preds) if preds else mark_node(args[1])}"
        return f"{kind} {table}" + (" ON TRUE" if "LATERAL" in kind else "")

    def order(self, args: list[Node], out: list[str]) -> None:
        if not args:
            return
        first = unwrap(args[0])
        items = o.array_items(first)
        if items is not None:
            for it in items:
                s = o.string_value(it)
                out.append((self.ident(s) or mark(s)) if s is not None else self.val(it))
            return
        s = o.string_value(first)
        col = (self.ident(s) or mark(s)) if s is not None else self.val(first)
        if len(args) > 1:
            d = o.string_value(args[1])
            if d is None:
                body = o.callback_body(args[1])
                dtext = txt(body) if body is not None else ""
                if "desc" in dtext:
                    col += " DESC"
                if "nullsLast" in dtext:
                    col += " NULLS LAST"
                elif "nullsFirst" in dtext:
                    col += " NULLS FIRST"
                if body is None:
                    self.notes.append(f"sort direction decided at run time: {mark_node(args[1])}")
            elif d.lower().startswith("desc"):
                col += " DESC" + (" NULLS LAST" if "nulls last" in d.lower() else " NULLS FIRST" if "nulls first" in d.lower() else "")
        out.append(col)

    def set_step(self, args: list[Node], assigns: list[str]) -> None:
        if len(args) == 2:
            assigns.append(f"{self.ref(args[0])} = {self.val(args[1])}")
            return
        a = unwrap(args[0]) if args else None
        if a is not None and a.type in ("arrow_function", "function_expression"):
            a = o.callback_body(a)
        obj = o.as_object(self.f, a, self.root) if a is not None else None
        if obj is None:
            assigns.append(f"{mark('columns of ' + txt(a))} = {mark_node(a)}")
            return
        if obj.maybe:
            self.notes.append("columns set under a condition: " + ", ".join(dict.fromkeys(k for k, _v, _t in obj.maybe)))
        for k, v in obj.entries + [(k, v) for k, v, _t in obj.maybe]:
            assigns.append(f"{self.name(k)} = {self.val(v)}")
        for e in obj.extra:
            assigns.append(f"{mark(e)} = {mark(e)}")

    def on_conflict(self, name: str, args: list[Node]) -> str:
        if name == "onDuplicateKeyUpdate":
            sets: list[str] = []
            self.set_step(args, sets)
            return " ON DUPLICATE KEY UPDATE " + ", ".join(sets)
        body = o.callback_body(args[0]) if args else None
        _b, steps = spine(body) if body is not None else (None, [])
        target, action, preds = "", "", []
        for sname, sargs, _c in steps:
            if sname == "column" and sargs:
                target = f" ({self.ref(sargs[0])})"
            elif sname == "columns" and sargs:
                target = " (" + ", ".join(self.ref(i) for i in (o.array_items(sargs[0]) or [])) + ")"
            elif sname == "constraint" and sargs:
                target = f" ON CONSTRAINT {o.quote(self.engine, o.string_value(sargs[0]) or 'constraint')}"
            elif sname == "expression" and sargs:
                target = f" ({self.val(sargs[0])})"
            elif sname == "doNothing":
                action = " DO NOTHING"
            elif sname == "doUpdateSet":
                sets = []
                self.set_step(sargs, sets)
                action = " DO UPDATE SET " + ", ".join(sets)
            elif sname in ("where", "whereRef"):
                preds.append(self.predicate(sargs, ref_right=sname == "whereRef"))
        if not action:
            return f" ON CONFLICT{target} DO NOTHING"
        return f" ON CONFLICT{target}{action}" + (" WHERE " + " AND ".join(preds) if preds else "")

