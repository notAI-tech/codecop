"""Drizzle builder chains and relational queries as SQL sites.

Tables are read from their definitions (`export const users = pgTable("users", { id: serial("id"), ... })`): the
variable, the table name, each key's column name and the dialect. A chain is recognised by the table it names:
`db.select(...).from(users)`, `db.insert(users)`, `db.update(users)`, `db.delete(users)`, and
`db.query.users.findMany({...})`. Conditions are the operator helpers (`eq`, `and`, `or`, `inArray`, `isNull`,
`like`, `between`, `exists`, ...) and sql`...` fragments.
"""

from __future__ import annotations

import os
import re

from tree_sitter import Node

from . import orm_ts as o
from .orm_ts import as_object, mark, mark_node, txt, unwrap
from .orm_ts_schema import climb, spine

NAME = "drizzle"
DEFINERS = {"pgTable": "postgres", "mysqlTable": "mysql", "sqliteTable": "sqlite", "singlestoreTable": "mysql",
            "cockroachTable": "postgres", "gelTable": "postgres"}
_TABLE_RX = (r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?:/\*.*?\*/\s*)?(?:[\w$]+\.)?(pgTable|mysqlTable|sqliteTable|"
             r"singlestoreTable|cockroachTable|gelTable|[\w$]*[sS]chema\.table|table{})\s*(?:<[^>]*>)?\(\s*(['\"`])([\w.$-]+)\3\s*,\s*(?=\{{)")
_TABLE = re.compile(_TABLE_RX.format(""))
# `import { sqliteTable as table } from "drizzle-orm/sqlite-core"`: the definer under a local name
_DEFINER_AS = re.compile(r"\b(" + "|".join(DEFINERS) + r")\s+as\s+([A-Za-z_$][\w$]*)")
_COLUMN = re.compile(r"^\s*(?:['\"]?)([\w$]+)(?:['\"]?)\s*:\s*([\w.$]+)\s*(?:<[^>]*>)?\(\s*(?:(['\"`])([^'\"`]*)\3)?")
_COMMENT = re.compile(r"""("(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'|`(?:[^`\\]|\\.)*`)|//[^\n]*|/\*.*?\*/""", re.S)
_RELATIONS = re.compile(r"\brelations\(\s*([\w$.]+)\s*,")
# `export const NOT_DELETED = sql`${users.deletedAt} IS NULL``: a module-level fragment, used by name here or elsewhere
_FRAGMENT = re.compile(r"(?m)^(?:export\s+)?const\s+([A-Za-z_$][\w$]*)\s*(?::[^=\n]+)?=\s*sql\s*(?:<[^`;]*?>)?\s*`")


def template_text(text: str, i: int) -> str | None:
    """The body of the template literal whose opening backtick is just before text[i], each `${...}` as «...»
    (`${sql.join(xs.map(...), sql`, `)}` as one «values»). None when it does not close."""
    out, n = [], len(text)
    while i < n:
        c = text[i]
        if c == "\\":
            out.append(text[i:i + 2])
            i += 2
        elif c == "`":
            return "".join(out).strip()
        elif text.startswith("${", i):
            j, depth, tick = i + 2, 1, 0
            while j < n and depth:
                d = text[j]
                if d == "`":
                    tick ^= 1
                elif d == "{" and not (tick and text[j - 1] != "$"):
                    depth += 1
                elif d == "}":
                    depth -= 1
                j += 1
            if depth:
                return None
            hole = " ".join(text[i + 2:j - 1].split())
            out.append("«" + ("values" if hole.startswith("sql.join(") else hole.replace("«", "<").replace("»", ">")) + "»")
            i = j
        else:
            out.append(c)
            i += 1
    return None


PRE = re.compile(rb"\.\s*(?:select|selectDistinct|selectDistinctOn|insert|update|delete)\s*\(|\.query\s*\.\s*[\w$]+\s*\.\s*(?:findMany|findFirst)\s*\(")
ROOTS = {"select": "select", "selectDistinct": "select", "selectDistinctOn": "select", "insert": "insert", "update": "update",
         "delete": "delete"}
COMPARE = {"eq": "=", "ne": "<>", "gt": ">", "gte": ">=", "lt": "<", "lte": "<=", "like": "LIKE", "notLike": "NOT LIKE",
           "ilike": "ILIKE", "notIlike": "NOT ILIKE", "arrayContains": "@>", "arrayContained": "<@", "arrayOverlaps": "&&"}
VECTOR = {"l2Distance": "<->", "l1Distance": "<+>", "innerProduct": "<#>", "cosineDistance": "<=>"}     # pgvector
AGG = {"count": "COUNT", "countDistinct": "COUNT", "sum": "SUM", "sumDistinct": "SUM", "avg": "AVG", "avgDistinct": "AVG",
       "min": "MIN", "max": "MAX"}
JOINS = {"innerJoin": "INNER JOIN", "leftJoin": "LEFT JOIN", "rightJoin": "RIGHT JOIN", "fullJoin": "FULL JOIN",
         "crossJoin": "CROSS JOIN", "innerJoinLateral": "INNER JOIN LATERAL", "leftJoinLateral": "LEFT JOIN LATERAL"}
TERMINAL = {"execute", "then", "all", "get", "run", "prepare", "catch", "finally", "iterator", "toSQL"}
NO_OP = {"$dynamic", "$withCache", "as", "getSQL", "$type"} | TERMINAL


class Table:
    __slots__ = ("var", "name", "rel", "columns", "engine", "relations")

    def __init__(self, var: str, name: str, rel: str, engine: str):
        self.var, self.name, self.rel, self.engine = var, name, rel, engine
        self.columns: dict[str, str] = {}
        self.relations: dict[str, dict] = {}        # name -> {kind, target var, fields, references}


def read_tables(rel: str, text: str) -> list[Table]:
    from .schema_ts import _balanced, _split_top
    out = []
    local = {m.group(2): m.group(1) for m in _DEFINER_AS.finditer(text)}
    rx = re.compile(_TABLE_RX.format("".join("|" + re.escape(n) for n in local))) if local else _TABLE
    for m in rx.finditer(text):
        end = _balanced(text, m.end(), "{", "}")
        if end < 0:
            continue
        t = Table(m.group(1), m.group(4), rel, DEFINERS.get(local.get(m.group(2), m.group(2)), ""))
        body = _COMMENT.sub(lambda c: c.group(1) or " ", text[m.end() + 1: end - 1])     # a comment may hold commas
        for part in _split_top(body):
            cm = _COLUMN.match(part)
            if cm:
                key, _ctype, _q, db_name = cm.groups()
                t.columns[key] = db_name if db_name and re.fullmatch(r"[\w$]+", db_name) else key
        if t.columns:
            out.append(t)
    return out


class Library:
    name = NAME

    def __init__(self, ctx, root, files, stats):
        self.ctx, self.stats = ctx, stats
        self.active = True
        self.tables: dict[str, list[Table]] = {}
        self.relation_texts: list[tuple[str, str]] = []
        self.fragments: dict[str, list[str]] = {}       # exported sql`...` constants by name, holes as «…»
        self.maybe: list[str] = []      # files with builder-shaped calls in packages that do not list drizzle-orm
        self.snake = False              # drizzle({ casing: "snake_case" }): keys are sent snake_case

    def wants(self, rel: str, src: bytes, deps) -> bool:
        if (b"Table(" in src or b".table(" in src or b"Table as " in src) and (b"drizzle-orm" in src or b".table(" in src):
            text = src.decode("utf-8", "replace")
            try:
                for t in read_tables(rel, text):
                    self.tables.setdefault(t.var, []).append(t)
            except Exception:
                pass
            if "relations(" in text:
                self.relation_texts.append((rel, text))
        elif b"relations(" in src and b"drizzle-orm" in src:
            self.relation_texts.append((rel, src.decode("utf-8", "replace")))
        if b"casing" in src and b"snake_case" in src and b"drizzle" in src:
            self.snake = True
        if b"sql" in src and b"drizzle-orm" in src and b"const " in src:
            text = src.decode("utf-8", "replace")
            for m in _FRAGMENT.finditer(text):
                body = template_text(text, m.end())
                if body:
                    self.fragments.setdefault(m.group(1), []).append(body)
        if not PRE.search(src):
            return False
        if "drizzle-orm" in deps or b"drizzle-orm" in src:
            return True
        self.maybe.append(rel)          # a package that uses the schema of another: taken when tables were read
        return False

    def prepare(self, wanted) -> None:
        from .schema_ts import _balanced, _split_top
        if self.tables:
            for rel in self.maybe:
                wanted.setdefault(rel, set()).add(NAME)
        if self.snake:
            for ts in self.tables.values():
                for t in ts:
                    t.columns = {k: (re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", v).lower() if v == k else v) for k, v in t.columns.items()}
        for rel, text in self.relation_texts:
            for m in _RELATIONS.finditer(text):
                owner = self.table(m.group(1).split(".")[-1], rel)
                arrow = text.find("=>", m.end())
                brace = text.find("{", arrow) if arrow >= 0 else -1
                if owner is None or brace < 0:
                    continue
                end = _balanced(text, brace, "{", "}")
                if end < 0:
                    continue
                for part in _split_top(text[brace + 1: end - 1]):
                    pm = re.match(r"\s*([\w$]+)\s*:\s*(one|many)\(\s*([\w$.]+)\s*(?:,\s*\{([\s\S]*)\})?", part)
                    if not pm:
                        continue
                    body = pm.group(4) or ""
                    fields = re.search(r"fields\s*:\s*\[([^\]]*)\]", body)
                    refs = re.search(r"references\s*:\s*\[([^\]]*)\]", body)
                    owner.relations[pm.group(1)] = {
                        "kind": pm.group(2), "target": pm.group(3).split(".")[-1],
                        "fields": re.findall(r"[\w$]+\.([\w$]+)", fields.group(1)) if fields else [],
                        "references": re.findall(r"[\w$]+\.([\w$]+)", refs.group(1)) if refs else [],
                        "name": (re.search(r"relationName\s*:\s*['\"]([^'\"]+)", body) or [None, ""])[1]}

    def table(self, var: str, rel: str) -> Table | None:
        # `import { sites as sitesTable } from "../db/schema"`: the local alias stands for the exported table
        var = self._alias.get(var, var) if rel == self._alias_rel else var
        cands = self.tables.get(var)
        if not cands:
            return None
        if len(cands) > 1 and len({c.name for c in cands}) == 1 and len({c.engine for c in cands}) > 1:
            # one table per dialect (a pgTable and a sqliteTable of one name): the dialect is the connection's, not the table's
            t = Table(cands[0].var, cands[0].name, cands[0].rel, "")
            t.columns, t.relations = cands[0].columns, cands[0].relations
            return t
        if len(cands) == 1 or len({c.name for c in cands}) == 1:
            return cands[0]
        a = rel.split("/")
        scored = sorted(((next((i for i, (x, y) in enumerate(zip(a, c.rel.split("/"))) if x != y), 0), c) for c in cands),
                        key=lambda s: -s[0])
        return scored[0][1] if scored[0][0] > scored[1][0] else None

    def table_of(self, node: Node | None, rel: str) -> Table | None:
        node = unwrap(node)
        if node is None:
            return None
        if node.type == "identifier":
            return self.table(txt(node), rel)
        if node.type == "member_expression":
            return self.table(txt(node.child_by_field_name("property")), rel)
        return None

    _alias: dict = {}
    _alias_rel = ""

    def sites(self, f) -> list:
        self._alias_rel = f.rel
        self._alias = {local: name for local, (_spec, name) in f.imports.items()
                       if name not in ("*", "default") and local != name and name in self.tables}
        out = []
        consumed: set[int] = set()
        found = []
        for call in f.calls:
            fn = unwrap(call.child_by_field_name("function"))
            if fn is None or fn.type != "member_expression":
                continue
            name = txt(fn.child_by_field_name("property"))
            args_node = call.child_by_field_name("arguments")
            if args_node is None or args_node.type != "arguments":
                continue
            args = [a for a in args_node.named_children if a.type != "comment"]
            if name in ("findMany", "findFirst"):
                holder = unwrap(fn.child_by_field_name("object"))
                if holder is not None and holder.type == "member_expression" and \
                        txt(unwrap(holder.child_by_field_name("object"))).endswith(".query") and \
                        (b"drizzle" in f.src or self.table(txt(holder.child_by_field_name("property")), f.rel) is not None):
                    found.append(("query", call, call, args, txt(holder.child_by_field_name("property"))))
                continue
            if name not in ROOTS:
                continue
            top = climb(call)
            _b, steps = spine(top)
            idx = next((i for i, s in enumerate(steps) if s[2].id == call.id), None)
            if idx is None:
                continue
            post = steps[idx + 1:]
            if ROOTS[name] == "select":
                from_step = next((s for s in post if s[0] == "from" and s[1]), None)
                if from_step is None:
                    continue
                target = from_step[1][0]
                # a table of the schema, or a subquery / CTE held in a variable in a file that uses Drizzle
                if self.table_of(target, f.rel) is None and not (b"drizzle" in f.src and unwrap(target).type in ("identifier", "call_expression")):
                    continue
            else:
                if not args or (self.table_of(args[0], f.rel) is None and not (b"drizzle-orm" in f.src)):
                    continue
                if name == "delete" and self.table_of(args[0], f.rel) is None:
                    continue
                if name in ("insert", "update") and self.table_of(args[0], f.rel) is None and \
                        not any(s[0] in ("values", "set") for s in post):
                    continue
            found.append((ROOTS[name], call, top, args, name))
        for kind, call, top, args, name in sorted(found, key=lambda r: (r[1].start_byte, -(r[2].end_byte - r[2].start_byte))):
            self.stats.see(NAME, f.test)
            if call.id in consumed:
                self.stats.ok(NAME, f.test, 0)
                continue
            line = call.start_point[0] + 1
            st = Statement(self, f, call, top, consumed)
            try:
                sql = st.relational(name, args) if kind == "query" else st.chain(kind, name, args)
            except Skip as e:
                self.stats.miss(NAME, f.test, str(e), f.rel, line)
                continue
            except Exception as e:
                if os.environ.get("CODECOP_ORM_DEBUG"):
                    raise
                self.stats.miss(NAME, f.test, f"internal error ({type(e).__name__})", f.rel, line)
                continue
            self.stats.ok(NAME, f.test, 1)
            out.append(o.make_site(f, top, txt(call.child_by_field_name("function")), st.engine, sql, top, library=NAME,
                                   table=st.main, operation=("query." + name) if kind == "query" else kind,
                                   confidence=o.CONFIDENCE[st.level], notes=st.notes))
        return out


class Skip(Exception):
    pass


class Statement:
    def __init__(self, lib: Library, f, root: Node, top: Node, consumed: set[int], parent: "Statement | None" = None):
        self.lib, self.f, self.root, self.top, self.consumed, self.parent = lib, f, root, top, consumed, parent
        self.engine = parent.engine if parent is not None else o.engine_of(f)
        self.notes: list[str] = parent.notes if parent is not None else []
        self._level = 2
        self.main = ""
        self.alias = ""
        self.locals: dict[str, Table] = {}       # callback parameters that stand for a table
        self.opt_values = 0
        self.alias_of: dict[str, Table] = parent.alias_of if parent is not None else {}      # alias label -> its table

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

    def q(self, name: str) -> str:
        return o.quote(self.engine, name)

    def tname(self, t: Table) -> str:
        return o.qname(self.engine, t.name)

    def use(self, t: Table) -> None:
        if t.engine and self.parent is None and not self.main:
            self.engine = t.engine
        if not self.main:
            self.main = t.name

    # -- expressions ---------------------------------------------------------------------
    def column(self, node: Node) -> str | None:
        """`users.id` -> "users"."id" when `users` is a table (or a callback parameter standing for one)."""
        if node.type != "member_expression":
            return None
        obj = unwrap(node.child_by_field_name("object"))
        prop = txt(node.child_by_field_name("property"))
        if obj is None:
            return None
        t = self.locals.get(txt(obj)) if obj.type == "identifier" else None
        if t is None:
            t = self.lib.table_of(obj, self.f.rel)
        if t is None and obj.type == "identifier":
            t = self.aliased(txt(obj))
        if t is None or prop not in t.columns:
            return None
        return f"{self.tname(t)}.{self.q(t.columns[prop])}"

    def aliased(self, name: str) -> Table | None:
        """`const parent = alias(users, "parent")`: the table under its alias (a self-join's second copy)."""
        try:
            decl = self.f._decl(name, self.root)
        except Exception:
            decl = None
        value = unwrap(decl[0].child_by_field_name("value")) if decl is not None and decl[0].type == "variable_declarator" else None
        if value is None or value.type != "call_expression" or txt(unwrap(value.child_by_field_name("function"))) not in ("alias", "aliasedTable"):
            return None
        a = value.child_by_field_name("arguments")
        args = [c for c in a.named_children if c.type != "comment"] if a is not None else []
        base = self.lib.table_of(args[0], self.f.rel) if len(args) == 2 else None
        label = o.string_value(args[1]) if base is not None else None
        if not label:
            return None
        t = Table(name, label, base.rel, base.engine)
        t.columns, t.relations = base.columns, base.relations
        self.locals[name] = t
        self.alias_of[label] = base
        return t

    def template(self, node: Node) -> str | None:
        try:
            res = self.f.resolve(node, self.root, 0)
        except Exception:
            res = None
        if res is None or not res.text.strip():
            return None
        return self.columns_in(res.text.strip())

    def columns_in(self, text: str, depth: int = 0) -> str:
        def swap(m: re.Match) -> str:       # ${users.id} inside sql`...` is a column, not a value
            inner = m.group(1)
            mm = re.fullmatch(r"([\w$]+)\.([\w$]+)", inner)
            if mm:
                t = self.locals.get(mm.group(1)) or self.lib.table(mm.group(1), self.f.rel)
                if t is not None and mm.group(2) in t.columns:
                    return f"{self.tname(t)}.{self.q(t.columns[mm.group(2)])}"
            t = self.lib.table(inner, self.f.rel) if re.fullmatch(r"[\w$]+", inner) else None
            if t is None and re.fullmatch(r"[\w$]+", inner) and depth < 4:
                return self.held_name(inner, depth + 1) or m.group(0)
            return self.tname(t) if t is not None else m.group(0)
        return re.sub(r"«([^»]*)»", swap, text)

    def sub(self, node: Node | None) -> tuple[str, str] | None:
        node = unwrap(node)
        if node is None or node.type != "call_expression":
            return None
        _b, steps = spine(node)
        for name, args, call in steps:
            if name in ROOTS:
                st = Statement(self.lib, self.f, call, node, self.consumed, parent=self)
                st.locals = dict(self.locals)
                sql = st.chain(ROOTS[name], name, args)
                self.consumed.add(call.id)
                return sql, st.alias
        return None

    def expr(self, node: Node | None) -> str:
        node = unwrap(node)
        if node is None:
            return mark("?")
        lit = o.literal(node)
        if lit is not None:
            return lit
        t = node.type
        if t == "member_expression":
            return self.column(node) or mark_node(node)
        if t in ("arrow_function", "function_expression"):
            body = o.callback_body(node)
            return self.expr(body) if body is not None else mark_node(node)
        if t == "call_expression":
            args_node = node.child_by_field_name("arguments")
            if args_node is not None and args_node.type == "template_string":
                return self.template(node) or mark_node(node)
            got = self.sub(node)
            if got is not None:
                return f"({got[0]})"
            fn = unwrap(node.child_by_field_name("function"))
            args = [a for a in args_node.named_children if a.type != "comment"] if args_node is not None else []
            name = txt(fn) if fn is not None and fn.type == "identifier" else \
                txt(fn.child_by_field_name("property")) if fn is not None and fn.type == "member_expression" else ""
            if fn is not None and fn.type == "member_expression" and name in ("as", "mapWith", "$type"):
                inner = self.expr(fn.child_by_field_name("object"))
                alias = o.string_value(args[0]) if name == "as" and args else None
                return inner + (f" AS {self.q(alias)}" if alias else "")
            if name in COMPARE and len(args) == 2:
                op = COMPARE[name]
                if op.endswith("ILIKE") and self.engine == "mysql":
                    op = op.replace("ILIKE", "LIKE")
                return f"{self.expr(args[0])} {op} {self.expr(args[1])}"
            if name in VECTOR and len(args) == 2:
                return f"{self.expr(args[0])} {VECTOR[name]} {self.expr(args[1])}"
            if name in ("and", "or"):
                parts = []
                for a in args:
                    ua = a if a.type == "spread_element" else unwrap(a)
                    if ua is None or o.is_undefined(ua):
                        continue
                    if ua.type == "spread_element":
                        held = o.list_items(self.f, ua.named_children[0] if ua.named_children else None, self.root)
                        if held is None:
                            parts.append(mark_node(ua))
                        else:           # const conditions = [eq(...)]; if (x) conditions.push(...)
                            parts.extend(self.expr(i) for i in held[0])
                            parts.extend(self.optional(i, i) for i in held[1])
                    elif ua.type in ("ternary_expression", "binary_expression", "identifier") and o.literal(ua) is None:
                        parts.append(self.optional(ua) if ua.type != "identifier" else self.held(ua))
                    else:
                        parts.append(self.expr(ua))
                if not parts:
                    return "TRUE"
                return "(" + f" {name.upper()} ".join(parts) + ")"
            if name == "not" and args:
                return f"NOT ({self.expr(args[0])})"
            if name in ("inArray", "notInArray") and len(args) == 2:
                got = self.sub(args[1]) or self.sub(self.builder_held(args[1]))
                inner = got[0] if got is not None else o.in_list(args[1])
                return f"{self.expr(args[0])} {'NOT IN' if name == 'notInArray' else 'IN'} ({inner})"
            if name in ("isNull", "isNotNull") and args:
                return f"{self.expr(args[0])} IS {'NOT ' if name == 'isNotNull' else ''}NULL"
            if name in ("between", "notBetween") and len(args) == 3:
                return f"{self.expr(args[0])} {'NOT ' if name == 'notBetween' else ''}BETWEEN {self.expr(args[1])} AND {self.expr(args[2])}"
            if name in ("exists", "notExists") and args:
                inner = self.expr(args[0])
                return f"{'NOT ' if name == 'notExists' else ''}EXISTS {inner if inner.startswith('(') else '(' + inner + ')'}"
            if name in ("asc", "desc") and args:
                return self.expr(args[0]) + (" DESC" if name == "desc" else "")
            if name in AGG:
                inner = self.expr(args[0]) if args else "*"
                return f"{AGG[name]}({'DISTINCT ' if name.endswith('Distinct') else ''}{inner})"
            return mark_node(node)
        if t == "identifier":
            return self.held(node)
        if t == "binary_expression":
            typed = o.typed_template(self.f, node)
            if typed:
                return self.columns_in(typed[0]) + (f" AS {self.q(typed[1])}" if typed[1] else "")
        if t in ("ternary_expression", "binary_expression"):
            got = self.optional(node)
            if got != mark("optional: " + txt(node)):
                return got
        return mark_node(node)

    def builder_held(self, node: Node | None) -> Node | None:
        """`const ids = db.select(...).from(t)...` declared before: the builder a name holds (a subquery), else None."""
        un = unwrap(node)
        if un is None or un.type != "identifier":
            return None
        try:
            decl = self.f._decl(txt(un), self.root)
        except Exception:
            return None
        if not decl or decl[2] or decl[0].type != "variable_declarator":
            return None
        value = unwrap(decl[0].child_by_field_name("value"))
        if value is None or value.type != "call_expression" or value.start_byte <= self.root.start_byte <= value.end_byte:
            return None
        return value

    def held(self, node: Node) -> str:
        """A name bound to a condition / fragment built just before: read it when it is one expression."""
        return self.held_name(txt(node), 0) or mark_node(node)

    def held_name(self, name: str, depth: int) -> str | None:
        try:
            decl = self.f._decl(name, self.root)
        except Exception:
            decl = None
        if decl is None:
            # a module-level sql`...` constant of another module: imported here, or named inside an imported fragment
            imp = self.f.imports.get(name)
            found = self.lib.fragments.get(imp[1] if imp and imp[1] not in ("*", "default") else name) if imp or depth else None
            return self.columns_in(found[0], depth) if found and len(set(found)) == 1 else None
        if decl[2] or decl[0].type != "variable_declarator":
            return None
        value = unwrap(decl[0].child_by_field_name("value"))
        if value is None or value.start_byte <= self.root.start_byte <= value.end_byte:
            return None
        if value.type == "ternary_expression":
            # const expr = flag ? sql`a` : sql`b`: one of the forms the statement runs in
            a = unwrap(value.child_by_field_name("consequence"))
            b = unwrap(value.child_by_field_name("alternative"))
            if a is not None and b is not None and not o.is_undefined(a) and not o.is_undefined(b) and \
                    a.type in ("call_expression", "binary_expression") and b.type in ("call_expression", "binary_expression"):
                got = self.fragment(a)
                if got is not None:
                    self.lower(1, f"`{name}` is one of two fragments chosen at run time: the first is shown")
                return got
            got = self.optional(value)          # const byDate = from ? gte(t.date, from) : undefined
            return got if got != mark("optional: " + txt(value)) else None
        if value.type == "binary_expression" and txt(value.child_by_field_name("operator")) == "&&":
            got = self.optional(value)
            return got if got != mark("optional: " + txt(value)) else None
        return self.fragment(value)

    def fragment(self, value: Node) -> str | None:
        """A condition helper call or an sql`...` / sql<T>`...` template, as SQL; None for anything else."""
        if value.type == "call_expression":
            fn = unwrap(value.child_by_field_name("function"))
            a = value.child_by_field_name("arguments")
            name = txt(fn) if fn is not None and fn.type == "identifier" else ""
            if name in COMPARE or name in ("and", "or", "not", "inArray", "isNull", "isNotNull", "between", "exists") or \
                    (a is not None and a.type == "template_string"):
                return self.expr(value)
        elif value.type == "binary_expression" and o.typed_template(self.f, value):
            return self.expr(value)
        return None

    def optional(self, node: Node, cond: Node | None = None) -> str:
        """A condition the code adds only when it has a value for it (`x ? eq(t.a, x) : undefined`, `x && eq(t.a, x)`,
        a condition pushed under an `if`): `«optional: <the condition as SQL>»`, its values left as the code's names."""
        if cond is None:
            un = unwrap(node)
            if un is not None and un.type == "ternary_expression":
                a, b = unwrap(un.child_by_field_name("consequence")), unwrap(un.child_by_field_name("alternative"))
                cond = b if a is None or o.is_undefined(a) or a.type == "null" else a
            elif un is not None and un.type == "binary_expression" and txt(un.child_by_field_name("operator")) == "&&":
                cond = unwrap(un.child_by_field_name("right"))
        raw = mark("optional: " + txt(node))
        while cond is not None and cond.type == "non_null_expression" and cond.named_children:
            cond = unwrap(cond.named_children[0])       # or(...)!
        if cond is None or cond.type != "call_expression":
            return raw
        sql = self.expr(cond)
        if sql.startswith("«") and sql.count("«") == 1 and sql.endswith("»"):
            return raw              # not a condition this module reads
        composite = txt(unwrap(cond.child_by_field_name("function"))) in ("and", "or")
        if "«optional:" in sql:
            return sql if composite else raw        # `xs.length ? and(...xs) : undefined`: the list's own parts
        top = self
        while top.parent is not None:
            top = top.parent
        out, last, used = [], 0, 0
        for m in re.finditer(r"«([^«»]*)»", sql):
            inner, left = m.group(1), "".join(out) + sql[last:m.start()]
            if re.search(r"(?:=|<>|<=|>=|<|>|\bLIKE)\s*$", left, re.I) and self.lib.table(inner.split(".")[0], self.f.rel) is None:
                if re.fullmatch(r"[A-Za-z_][\w.]*", inner):
                    name = inner
                else:
                    name = re.sub(r"\W+", "_", inner).strip("_")[:48]
                    name = name if re.match(r"[A-Za-z_]", name) else "v_" + name
            elif re.search(r"\b(?:IN|ANY|ALL)\s*\((?:[^()]|\([^()]*\))*$|\bBETWEEN\s*$|\bBETWEEN\s+\S+\s+AND\s*$", left, re.I):
                used += 1
                name = f"${8000 + top.opt_values + used}"       # a list or a bound: a name only reads as a value after an operator
            else:
                return sql if composite else raw    # a part that is not a value: nothing to write as one filter
            out.append(sql[last:m.start()] + name)
            last = m.end()
        top.opt_values += used
        return "«optional: " + "".join(out) + sql[last:] + "»"

    def all_columns(self, t: Table) -> list[str]:
        return [f"{self.tname(t)}.{self.q(c)}" for c in t.columns.values()]

    def fields(self, node: Node | None) -> list[str] | None:
        obj = as_object(self.f, node, self.root) if node is not None else None
        if obj is None:
            return None
        out = []
        for k, v in obj.entries:
            uv = unwrap(v)
            if uv is not None and uv.type == "object":      # a nested selection: { team: { id: teams.id, name: teams.name } }
                out.extend(self.fields(uv) or [mark_node(uv)])
                continue
            whole = self.lib.table_of(uv, self.f.rel) if uv is not None and uv.type in ("identifier", "member_expression") else None
            if whole is not None and (uv.type == "identifier" or self.column(uv) is None):
                out.extend(self.all_columns(whole))         # { user: users }: every column of the table
                continue
            e = self.expr(uv)
            needs_alias = uv is not None and uv.type == "call_expression" and " AS " not in e
            out.append(e + (f" AS {self.q(k)}" if needs_alias else ""))
        out += [mark(e) for e in obj.extra]
        return out

    def source(self, node: Node | None) -> tuple[str, Table | None]:
        """(FROM text, table) of a `from` / join argument: a table, a subquery, or a builder held in a name."""
        t = self.lib.table_of(node, self.f.rel)
        if t is not None:
            self.use(t)
            return self.tname(t), t
        un = unwrap(node)
        t = (self.locals.get(txt(un)) or self.aliased(txt(un))) if un is not None and un.type == "identifier" else None
        if t is not None and t.name in self.alias_of:
            base = self.alias_of[t.name]
            self.use(base)
            return f"{self.tname(base)} AS {self.q(t.name)}", t
        got = self.sub(node)
        if got is not None:
            return f"({got[0]})" + (f" AS {self.q(got[1])}" if got[1] else ""), None
        un = unwrap(node)
        if un is not None and un.type == "identifier":
            try:
                decl = self.f._decl(txt(un), self.root)
            except Exception:
                decl = None
            value = unwrap(decl[0].child_by_field_name("value")) if decl is not None and decl[0].type == "variable_declarator" else None
            got = self.sub(value) if value is not None and not (value.start_byte <= self.root.start_byte <= value.end_byte) else None
            if got is not None:
                return f"({got[0]}) AS {self.q(got[1] or txt(un))}", None
        raise Skip("the table object is not a pgTable / mysqlTable / sqliteTable definition that could be read")

    # -- builder chains ------------------------------------------------------------------
    def chain(self, kind: str, root_name: str, root_args: list[Node]) -> str:
        _b, steps = spine(self.top)
        idx = next(i for i, s in enumerate(steps) if s[2].id == self.root.id)
        pre, post = steps[:idx], steps[idx + 1:]
        if any(s[0] in ("with", "$with") for s in pre):
            self.notes.append("the statement starts with a WITH clause that is not shown")
        cols: list[str] | None = None
        froms: list[str] = []
        from_tables: list[Table] = []
        joins: list[str] = []
        wheres: list[str] = []
        groups: list[str] = []
        havings: list[str] = []
        orders: list[str] = []
        sets: list[str] = []
        limit = offset = ""
        values: Node | None = None
        assigns: list[str] = []
        conflict = ""
        returning: list[str] | None = None
        lock = ""
        target: Table | None = None
        executed = False
        distinct = "DISTINCT " if root_name == "selectDistinct" else ""
        if kind == "select":
            if root_args:
                first = root_args[1] if root_name == "selectDistinctOn" and len(root_args) > 1 else root_args[0]
                if root_name == "selectDistinctOn":
                    on = o.array_items(root_args[0]) or []
                    distinct = f"DISTINCT ON ({', '.join(self.expr(i) for i in on)}) "
                    first = root_args[1] if len(root_args) > 1 else None
                cols = self.fields(first) if first is not None else None
                if cols is None and first is not None:
                    cols = [mark_node(first)]
        else:
            target = self.lib.table_of(root_args[0], self.f.rel) if root_args else None
            if target is None:
                raise Skip("table chosen at run time")
            self.use(target)
        for name, args, call in post:
            if name in NO_OP:
                executed = executed or name in TERMINAL
                if name == "as" and args and call.id == post[-1][2].id:
                    self.alias = o.string_value(args[0]) or ""
                continue
            if name == "from" and args:
                text, t = self.source(args[0])
                froms.append(text)
                if t is not None:
                    from_tables.append(t)
            elif name in JOINS and args:
                text, t = self.source(args[0])
                if t is not None:
                    from_tables.append(t)
                joins.append(f" {JOINS[name]} {text}" + (f" ON {self.expr(args[1])}" if len(args) > 1 else ""))
            elif name == "where" and args:
                w = self.expr(args[0])
                wheres.append(w[1:-1] if w.startswith("(") and w.endswith(")") and " OR " not in w and w.count("(") == 1 else w)
            elif name == "having" and args:
                havings.append(self.expr(args[0]))
            elif name == "groupBy":
                for a in args:
                    groups.extend(self.expr(i) for i in (o.array_items(a) or [a]))
            elif name == "orderBy":
                for a in args:
                    ua = unwrap(a)
                    if ua is not None and ua.type in ("arrow_function", "function_expression"):
                        ua = o.callback_body(ua)
                    orders.extend(self.expr(i) for i in (o.array_items(ua) or [ua]))
            elif name == "limit" and args:
                limit = o.value(args[0])
            elif name == "offset" and args:
                offset = o.value(args[0])
            elif name == "for" and args:
                lock = f" FOR {(o.string_value(args[0]) or 'update').upper()}"
            elif name in ("union", "unionAll", "intersect", "except") and args:
                got = self.sub(args[0])
                sets.append(f" {'UNION ALL' if name == 'unionAll' else name.upper()} {got[0] if got else 'SELECT * FROM ' + mark_node(args[0])}")
            elif name == "values" and args:
                values = args[0]
            elif name == "select" and kind == "insert" and args:
                values = args[0]
            elif name == "set" and args:
                self.assign(args[0], target, assigns)
            elif name in ("onConflictDoUpdate", "onConflictDoNothing", "onDuplicateKeyUpdate"):
                conflict = self.on_conflict(name, args, target)
            elif name == "returning":
                returning = (self.fields(args[0]) if args else None) or (self.plain_columns(target) if target else ["*"])
            else:
                self.lower(1, f"step .{name}() is not translated")
        if not executed and self.parent is None:
            p = self.top.parent
            while p is not None and p.type in ("parenthesized_expression",):
                p = p.parent
            if p is None or p.type != "await_expression":
                self.lower(1, "the builder is not awaited in this expression: it is continued, passed on or used as a subquery elsewhere")
        where = (" WHERE " + " AND ".join(wheres)) if wheres else ""
        ret = (" RETURNING " + ", ".join(returning)) if returning else ""
        if kind == "select":
            if not froms:
                raise Skip("no table in from()")
            if cols is None:
                cols = [c for t in from_tables for c in self.all_columns(t)] or ["*"]
            return (f"SELECT {distinct}{', '.join(cols)} FROM {', '.join(froms)}{''.join(joins)}{where}"
                    + (" GROUP BY " + ", ".join(groups) if groups else "") + (" HAVING " + " AND ".join(havings) if havings else "")
                    + "".join(sets) + (" ORDER BY " + ", ".join(orders) if orders else "")
                    + (f" LIMIT {limit}" if limit else "") + (f" OFFSET {offset}" if offset else "") + lock)
        tbl = self.tname(target)
        if kind == "insert":
            uv = unwrap(values)
            got = self.sub(uv) if uv is not None else None
            if got is not None:
                return f"INSERT INTO {tbl} {got[0]}{conflict}{ret}"
            rows = o.array_items(uv)
            first = rows[0] if rows else uv
            if rows is None and uv is not None and uv.type == "call_expression":       # xs.map((x) => ({...}))
                a = uv.child_by_field_name("arguments")
                cb = o.callback_body(a.named_children[0]) if a is not None and a.type == "arguments" and a.named_children else None
                first = cb if cb is not None and cb.type == "object" else uv
            obj = as_object(self.f, first, self.root) if first is not None else None
            if obj is None or not (obj.entries or obj.extra):
                return f"INSERT INTO {tbl} ({mark('columns of ' + txt(uv))}) VALUES ({mark_node(uv)}){conflict}{ret}"
            pairs = obj.entries + [(k, v) for k, v, _t in obj.maybe]
            names = [self.q(target.columns.get(k, k)) for k, _ in pairs] + [mark(e) for e in obj.extra]
            vals = [self.expr(v) for _, v in pairs] + [mark(e) for e in obj.extra]
            return f"INSERT INTO {tbl} ({', '.join(names)}) VALUES ({', '.join(vals)}){conflict}{ret}"
        if kind == "update":
            if not assigns:
                assigns = [f"{mark('columns')} = {mark('values')}"]
            return f"UPDATE {tbl} SET {', '.join(assigns)}{where}{ret}"
        return f"DELETE FROM {tbl}{where}{ret}"

    def plain_columns(self, t: Table) -> list[str]:
        return [self.q(c) for c in t.columns.values()]

    def assign(self, node: Node, target: Table, out: list[str]) -> None:
        obj = as_object(self.f, node, self.root)
        if obj is None:
            out.append(f"{mark('columns of ' + txt(node))} = {mark_node(node)}")
            return
        if obj.maybe:
            self.notes.append("columns set under a condition: " + ", ".join(dict.fromkeys(k for k, _v, _t in obj.maybe)))
        for k, v in obj.entries + [(k, v) for k, v, _t in obj.maybe]:
            if o.is_undefined(v):
                continue
            out.append(f"{self.q(target.columns.get(k, k))} = {self.expr(v)}")
        out.extend(f"{mark(e)} = {mark(e)}" for e in obj.extra)

    def on_conflict(self, name: str, args: list[Node], target: Table) -> str:
        obj = as_object(self.f, args[0], self.root) if args else None
        sets: list[str] = []
        if obj is not None and obj.get("set") is not None:
            self.assign(obj.get("set"), target, sets)
        if name == "onDuplicateKeyUpdate":
            return " ON DUPLICATE KEY UPDATE " + (", ".join(sets) or f"{mark('columns')} = {mark('values')}")
        tnode = unwrap(obj.get("target")) if obj is not None and obj.get("target") is not None else None
        cols = []
        for it in (o.array_items(tnode) or ([tnode] if tnode is not None else [])):
            c = self.column(unwrap(it)) if unwrap(it) is not None else None
            cols.append(c.split(".")[-1] if c else mark_node(it))
        tgt = f" ({', '.join(cols)})" if cols else ""

        def cond(key: str) -> str:
            node = obj.get(key) if obj is not None else None
            return f" WHERE {self.expr(self._callback(node, target))}" if node is not None and tgt else ""
        # onConflictDoNothing's `where` and `targetWhere` choose the partial index; DoUpdate's `where` (older) and
        # `setWhere` guard the update
        if name == "onConflictDoNothing":
            return f" ON CONFLICT{tgt}{cond('targetWhere') or cond('where')} DO NOTHING"
        return (f" ON CONFLICT{tgt}{cond('targetWhere')} DO UPDATE SET " + (", ".join(sets) or f"{mark('columns')} = {mark('values')}")
                + (cond("setWhere") or cond("where")))

    # -- relational queries: db.query.users.findMany({ where, with, columns, orderBy, limit }) --------------
    def relational(self, accessor: str, args: list[Node]) -> str:
        t = self.lib.table(accessor, self.f.rel)
        if t is None:
            raise Skip("db.query.<name>: no table of that name in the schema")
        self.use(t)
        obj = as_object(self.f, args[0], self.root) if args else None
        if args and obj is None:
            self.lower(1, "the options are built elsewhere: only the table and the operation are known")
            return f"SELECT {', '.join(self.all_columns(t))} FROM {self.tname(t)} {mark_node(args[0])}"
        fn = unwrap(self.root.child_by_field_name("function"))
        first = txt(fn.child_by_field_name("property")) == "findFirst"
        return self._relational(t, obj, first, None, 1)

    def _callback(self, node: Node | None, t: Table) -> Node | None:
        """`(users, { eq }) => eq(users.id, 1)`: the first parameter stands for the table."""
        un = unwrap(node)
        if un is not None and un.type in ("arrow_function", "function_expression"):
            from .typescript import params_of
            params = params_of(un)
            if params and params[0].type == "identifier":
                self.locals[txt(params[0])] = t
            return o.callback_body(un)
        return un

    def _relational(self, t: Table, obj, first: bool, join: str | None, depth: int) -> str:
        cols = self.all_columns(t)
        if obj is not None and obj.get("columns") is not None:
            cobj = as_object(self.f, obj.get("columns"), self.root)
            if cobj is not None:
                picked = [k for k, v in cobj.entries if txt(unwrap(v)) == "true"]
                dropped = {k for k, v in cobj.entries if txt(unwrap(v)) == "false"}
                keys = picked or [k for k in t.columns if k not in dropped]
                cols = [f"{self.tname(t)}.{self.q(t.columns[k])}" for k in keys if k in t.columns]
        laterals = ""
        with_obj = as_object(self.f, obj.get("with"), self.root) if obj is not None and obj.get("with") is not None else None
        for k, v in (with_obj.entries if with_obj is not None else []):
            rel = t.relations.get(k)
            target = self.lib.table(rel["target"], t.rel) if rel else None
            if rel is None or target is None or depth > o.SETTINGS["orm_max_relation_depth"]:
                self.lower(1, f"relation `{k}` of {t.name} could not be read from relations()")
                continue
            if rel["fields"] and rel["references"]:
                on = " AND ".join(f"{self.tname(target)}.{self.q(target.columns.get(b, b))} = {self.tname(t)}.{self.q(t.columns.get(a, a))}"
                                  for a, b in zip(rel["fields"], rel["references"]))
            else:       # the key is on the other side: its `one(...)` back to this table
                back = next((r for r in target.relations.values() if r["target"] == t.var and r["fields"]
                             and (not rel.get("name") or r.get("name") == rel.get("name"))), None)
                if back is None:
                    self.lower(1, f"relation `{k}` of {t.name}: the key columns are not stated")
                    continue
                on = " AND ".join(f"{self.tname(target)}.{self.q(target.columns.get(a, a))} = {self.tname(t)}.{self.q(t.columns.get(b, b))}"
                                  for a, b in zip(back["fields"], back["references"]))
            sub_obj = as_object(self.f, v, self.root) if unwrap(v) is not None and unwrap(v).type == "object" else None
            inner = self._relational(target, sub_obj, rel["kind"] == "one", on, depth + 1)
            laterals += f" LEFT JOIN LATERAL ({inner}) AS {self.q(k)} ON TRUE"
            cols.append(f"{self.q(k)}.*")
        if laterals:
            self.notes.append("relational query: `with` relations are LATERAL joins in this statement")
        wheres = [join] if join else []
        if obj is not None and obj.get("where") is not None:
            wheres.append(self.expr(self._callback(obj.get("where"), t)))
        sql = f"SELECT {', '.join(cols)} FROM {self.tname(t)}{laterals}" + (" WHERE " + " AND ".join(wheres) if wheres else "")
        if obj is not None and obj.get("orderBy") is not None:
            body = self._callback(obj.get("orderBy"), t)
            sql += " ORDER BY " + ", ".join(self.expr(i) for i in (o.array_items(body) or [body]))
        if obj is not None and obj.get("limit") is not None:
            sql += f" LIMIT {o.value(obj.get('limit'))}"
        elif first:
            sql += " LIMIT 1"
        if obj is not None and obj.get("offset") is not None:
            sql += f" OFFSET {o.value(obj.get('offset'))}"
        return sql
