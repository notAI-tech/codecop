"""Knex query-builder chains and schema-builder calls as SQL sites.

A chain starts at a Knex handle: `knex("users")`, `trx("users")`, `db("users")`, `this.knex("users")`,
`knex.select(...).from("users")`, `knex.insert({...}).into("users")`, `knex.table("users")`, `knex.from(...)`.
The handle is a name Knex is known by (`knex`, `trx`, `db`, `database`, `transaction`, a `this.knex` / `this.#knex`
field, `options.transacting`) in a file of a package that depends on knex or imports it.

The chain's steps are read in order: select / column / first / pluck / count / sum / min / max / avg / distinct,
from / into / table, every where form (`where(obj)`, `where(col, value)`, `where(col, op, value)`, `where(fn)` as a
group, whereIn / whereNotIn / whereNull / whereNotNull / whereBetween / whereLike / whereILike / whereExists /
whereRaw and their `and` / `or` / `not` forms), join / leftJoin / ... (`on` callbacks included), orderBy, groupBy,
having, limit, offset, insert, update, del / delete, increment / decrement, returning, onConflict().merge() / ignore(),
forUpdate, with, raw fragments (`?` bound values, `??` identifiers). A chain kept in a variable gets the later
`q.where(...)` calls of the same function; those under a condition become one «optional» run-time part each.

`knex.schema.createTable / alterTable / dropTable / hasTable / hasColumn / renameTable` give the DDL (or catalog read)
Knex sends, and `createTable` / `alterTable` callbacks give the tables of the schema (`KnexSchema.tables`).
Anything only known at run time (a table in a variable, a callback passed to `modify`, a spread object) is a
«run-time part»; nothing is invented.
"""

from __future__ import annotations

import os
import re

from tree_sitter import Node, Parser

from . import orm_ts as o
from .orm_ts import mark, mark_node, txt, unwrap
from .orm_ts_schema import climb, in_down, spine

NAME = "knex"
HANDLE = re.compile(r"^(?:this\.|self\.|options\.|opts\.|ctx\.|db\.|deps\.|context\.)?(?:#|_)?(?:knex\w*|\w*Knex|trx|tx|db|database|"
                    r"transaction|transacting|conn|connection|dbConn|qb|knexInstance)$")
PRE = re.compile(rb"\bknex\b|\bKnex\b")
STARTS = {"select", "from", "table", "into", "insert", "update", "del", "delete", "count", "countDistinct", "sum", "min",
          "max", "avg", "first", "pluck", "distinct", "with", "withRecursive", "queryBuilder", "column", "columns", "where",
          "truncate", "increment", "decrement", "distinctOn", "upsert"}
NO_OP = {"transacting", "timeout", "connection", "debug", "options", "clone", "queryContext", "then", "catch", "finally",
         "asCallback", "stream", "pipe", "toString", "toQuery", "toSQL", "returning_", "skipLocked", "noWait", "as", "on",
         "hintComment", "comment", "clearCounters"}
JOINS = {"join": "INNER JOIN", "innerJoin": "INNER JOIN", "leftJoin": "LEFT JOIN", "leftOuterJoin": "LEFT OUTER JOIN",
         "rightJoin": "RIGHT JOIN", "rightOuterJoin": "RIGHT OUTER JOIN", "fullOuterJoin": "FULL OUTER JOIN",
         "outerJoin": "FULL OUTER JOIN", "crossJoin": "CROSS JOIN"}
AGG = {"count": "COUNT", "countDistinct": "COUNT", "sum": "SUM", "sumDistinct": "SUM", "min": "MIN", "max": "MAX",
       "avg": "AVG", "avgDistinct": "AVG"}
SCHEMA = {"createTable", "createTableIfNotExists", "alterTable", "table", "dropTable", "dropTableIfExists", "hasTable",
          "hasColumn", "renameTable", "raw", "createView", "dropView", "createSchema", "dropSchema"}
TYPES = {"increments": "serial", "bigIncrements": "bigserial", "integer": "integer", "bigInteger": "bigint",
         "bigint": "bigint", "tinyint": "smallint", "smallint": "smallint", "mediumint": "integer", "text": "text",
         "string": "varchar(255)", "float": "real", "double": "double precision", "decimal": "decimal", "boolean": "boolean",
         "date": "date", "datetime": "timestamptz", "timestamp": "timestamptz", "time": "time", "binary": "bytea",
         "enu": "text", "enum": "text", "json": "json", "jsonb": "jsonb", "uuid": "uuid", "specificType": "",
         "geometry": "geometry", "geography": "geography", "point": "point"}


def _handle(text: str) -> bool:
    return bool(HANDLE.match(text.replace(" ", "")))


def _str(node: Node | None) -> str | None:
    return o.string_value(node)


class Skip(Exception):
    pass


# ---- the schema builder ---------------------------------------------------------------------------------------

def _column_defs(f_text: str, body: Node | None, param: str) -> tuple[list[dict], list[str], list[str], list[dict], list[str]]:
    """Column calls in a createTable / alterTable callback: (columns, primary key, dropped, indexes, other actions)."""
    cols: list[dict] = []
    pk: list[str] = []
    dropped: list[str] = []
    idx: list[dict] = []
    other: list[str] = []
    if body is None:
        return cols, pk, dropped, idx, other
    stack = [body]
    seen: set[int] = set()
    while stack:
        n = stack.pop()
        if n.type == "call_expression" and n.id not in seen:
            base, steps = spine(n)
            for _s, _a, c in steps:
                seen.add(c.id)
            if base is not None and txt(base) == param and steps:
                name, args, _c = steps[0]
                mods = [s[0] for s in steps[1:]]
                first = _str(args[0]) if args else None
                if name in TYPES and first:
                    ctype = TYPES[name]
                    if name == "specificType" and len(args) > 1:
                        ctype = _str(args[1]) or "text"
                    elif name == "string" and len(args) > 1 and o.literal(args[1]) and o.literal(args[1]).isdigit():
                        ctype = f"varchar({o.literal(args[1])})"
                    elif name in ("timestamp", "datetime") and len(args) > 1 and "useTz: false" in txt(args[1]):
                        ctype = "timestamp"
                    notnull = "notNullable" in mods or "primary" in mods or name in ("increments", "bigIncrements")
                    cols.append({"name": first, "type": ctype + (" NOT NULL" if notnull else ""),
                                 "alter": "alter" in mods})
                    if "primary" in mods or name in ("increments", "bigIncrements"):
                        pk.append(first)
                    if "unique" in mods:
                        idx.append({"name": "", "columns": [first], "unique": True})
                    if "index" in mods:
                        idx.append({"name": "", "columns": [first], "unique": False})
                elif name in ("timestamps",):
                    cols += [{"name": "created_at", "type": "timestamptz"}, {"name": "updated_at", "type": "timestamptz"}]
                elif name in ("primary", "unique", "index") and args:
                    items = o.array_items(args[0])
                    names = [_str(i) for i in items] if items is not None else ([first] if first else [])
                    names = [x for x in names if x]
                    if names:
                        if name == "primary":
                            pk = names
                        else:
                            idx.append({"name": _str(args[1]) if len(args) > 1 else "", "columns": names, "unique": name == "unique"})
                elif name in ("dropColumn", "dropColumns"):
                    dropped += [x for x in (_str(a) for a in args) if x]
                elif name in ("renameColumn",) and len(args) == 2 and _str(args[0]) and _str(args[1]):
                    other.append(f'RENAME COLUMN "{_str(args[0])}" TO "{_str(args[1])}"')
                elif name in ("foreign",) and first:
                    target = next((s for s in steps if s[0] == "references"), None)
                    table = next((s for s in steps if s[0] == "inTable"), None)
                    ref = _str(target[1][0]) if target and target[1] else None
                    tab = _str(table[1][0]) if table and table[1] else None
                    if ref and "." in ref and not tab:
                        tab, ref = ref.split(".", 1)
                    if ref and tab:
                        other.append(f'ADD FOREIGN KEY ("{first}") REFERENCES "{tab}" ("{ref}")')
                elif name in ("dropForeign", "dropIndex", "dropUnique", "dropPrimary", "dropTimestamps", "setNullable",
                              "dropNullable", "comment", "engine", "charset", "collate", "inherits", "check", "dropChecks"):
                    other.append(name)
            elif base is None or txt(base) != param:
                # a helper handed the table builder and a column name: `primaryKeyAsGeneratedIdentity(table, 'project_id')`
                fn = unwrap(n.child_by_field_name("function"))
                a = n.child_by_field_name("arguments")
                args = [x for x in (a.named_children if a is not None else []) if x.type != "comment"]
                if fn is not None and fn.type == "identifier" and len(args) >= 2 and txt(unwrap(args[0])) == param and _str(args[1]):
                    col = _str(args[1])
                    if re.fullmatch(r"[A-Za-z_]\w*", col) and all(c["name"] != col for c in cols):
                        helper = txt(fn).lower()
                        ctype = "uuid" if col.endswith("uuid") else "integer" if col.endswith("_id") or "identity" in helper or "increments" in helper else "text"
                        cols.append({"name": col, "type": ctype + (" NOT NULL" if "primary" in helper or "identity" in helper else ""),
                                     "alter": False})
                        if "primary" in helper:
                            pk.append(col)
        stack.extend(reversed(n.children))
    return cols, pk, dropped, idx, other


class KnexSchema:
    """Tables created and altered through `knex.schema` (migrations)."""

    def __init__(self):
        self.created: list[tuple[str, int, str, list[dict], list[str], list[dict]]] = []
        self.altered: list[tuple[str, str, list[dict], list[str]]] = []

    @staticmethod
    def wants(src: bytes) -> bool:
        return (b"createTable" in src or b"alterTable" in src) and b"knex" in src.lower()

    def add(self, rel: str, src: bytes) -> None:
        from .typescript import language_for
        tree = Parser(language_for(rel)).parse(src)
        stack = [tree.root_node]
        while stack:
            n = stack.pop()
            stack.extend(n.children)
            if n.type != "call_expression":
                continue
            fn = unwrap(n.child_by_field_name("function"))
            if fn is None or fn.type != "member_expression":
                continue
            head = txt(fn.child_by_field_name("property"))
            if head not in ("createTable", "createTableIfNotExists", "alterTable", "table") or \
                    not txt(fn.child_by_field_name("object")).endswith("schema"):
                continue
            a = n.child_by_field_name("arguments")
            args = [x for x in (a.named_children if a is not None else []) if x.type != "comment"]
            name = _str(args[0]) if args else None
            if not name and args and unwrap(args[0]) is not None and unwrap(args[0]).type == "identifier":
                # `const TABLE = 'organization_settings'` in the migration file, then alterTable(TABLE, ...)
                m = re.search(rb"(?:const|let|var)\s+" + re.escape(txt(unwrap(args[0])).encode()) + rb"\s*(?::\s*\w+\s*)?=\s*['\"`]([\w.]+)['\"`]", src)
                name = m.group(1).decode() if m else None
            if not name or len(args) < 2 or in_down(n):
                continue
            cb = unwrap(args[1])
            if cb is None or cb.type not in ("arrow_function", "function_expression", "function"):
                continue
            params = cb.child_by_field_name("parameters") or cb.child_by_field_name("parameter")
            param = txt(params.named_children[0] if params is not None and params.named_children else params).split(":")[0].strip("() ")
            cols, pk, dropped, idx, _other = _column_defs(rel, cb.child_by_field_name("body"), param)
            if head.startswith("create"):
                if cols:
                    self.created.append((rel, n.start_point[0] + 1, name, cols, pk, idx))
            elif cols or dropped:
                self.altered.append((rel, name, [c for c in cols if not c.get("alter")], dropped))

    def tables(self) -> list:
        from .schema_ts import TsTable
        by_name: dict[str, list] = {}
        out = []
        for rel, line, name, cols, pk, idx in self.created:
            t = TsTable(name=name, defined_at=[f"{rel}:{line}"], columns=[{"name": c["name"], "type": c["type"]} for c in cols],
                        primary_key=", ".join(pk), indexes=[dict(i) for i in idx])
            by_name.setdefault(name, []).append(t)
            out.append(t)
        for rel, name, cols, dropped in sorted(self.altered, key=lambda a: a[0]):
            ts = by_name.get(name)
            if not ts:
                continue
            # the migrations' own table, not a copy a script or test creates for itself (a seed or benchmark script)
            t = next((x for x in reversed(ts) if re.search(r"(^|/)migrat", x.defined_at[0]) and
                      not re.search(r"(^|/)(scripts?|tests?|__tests__)/|\.(test|spec|integration)\.", x.defined_at[0])), ts[-1])
            have = {c["name"] for c in t.columns}
            t.columns += [{"name": c["name"], "type": c["type"]} for c in cols if c["name"] not in have]
            t.columns = [c for c in t.columns if c["name"] not in dropped]
        return out


# ---- the library --------------------------------------------------------------------------------------------------

class Library:
    name = NAME

    def __init__(self, ctx, root, files, stats):
        self.ctx, self.stats = ctx, stats
        self.active = True

    def wants(self, rel: str, src: bytes, deps) -> bool:
        if not ("knex" in deps or b"knex" in src) or b"drizzle-orm" in src or b"from 'kysely'" in src or b'from "kysely"' in src:
            return False
        return bool(PRE.search(src) or b"trx(" in src or b"db(" in src)

    def prepare(self, wanted) -> None:
        pass

    def sites(self, f) -> list:
        from .typescript import param_index
        out = []
        done: list[tuple[int, int]] = []
        tops: list[tuple[Node, Node, bool]] = []
        for call in f.calls:
            fn = unwrap(call.child_by_field_name("function"))
            if fn is None:
                continue
            if fn.type in ("identifier", "member_expression") and _handle(txt(fn)):
                a = call.child_by_field_name("arguments")
                args = [x for x in (a.named_children if a is not None and a.type == "arguments" else []) if x.type != "comment"]
                if len(args) != 1 or not (_str(args[0]) is not None or unwrap(args[0]).type in ("identifier", "member_expression", "template_string")):
                    continue
                if fn.type == "member_expression" and txt(fn.child_by_field_name("property")) in STARTS | SCHEMA:
                    continue
                # The imported Knex factory constructs a client. A local handle (often
                # also called knex) can still receive a dynamic table name.
                if fn.type == "identifier" and f.imports.get(txt(fn), ("",))[0] == "knex" and _str(args[0]) is None \
                        and climb(call) == call and not any(param_index(scope, txt(fn)) is not None for scope in f._scopes(call)):
                    continue
                tops.append((call, climb(call), False))
            elif fn.type == "member_expression":
                prop = txt(fn.child_by_field_name("property"))
                recv = unwrap(fn.child_by_field_name("object"))
                if recv is None:
                    continue
                rt = txt(recv)
                if prop in STARTS and _handle(rt):
                    tops.append((call, climb(call), False))
                elif prop in SCHEMA and rt.endswith(".schema") and _handle(rt[: -len(".schema")]):
                    tops.append((call, call, True))
        tops.sort(key=lambda t: (t[1].start_byte, -t[1].end_byte))
        for base, top, ddl in tops:
            if any(s <= top.start_byte and top.end_byte <= e for s, e in done):
                continue
            self.stats.see(NAME, f.test)
            line = top.start_point[0] + 1
            try:
                made = Ddl(f, base).run() if ddl else Chain(f, base, top).run()
            except Skip as e:
                self.stats.miss(NAME, f.test, str(e), f.rel, line)
                continue
            except Exception as e:
                if os.environ.get("CODECOP_ORM_DEBUG"):
                    raise
                self.stats.miss(NAME, f.test, f"internal error ({type(e).__name__})", f.rel, line)
                continue
            done.append((top.start_byte, top.end_byte))
            self.stats.ok(NAME, f.test, len(made))
            out.extend(made)
        return out


def _site(f, node: Node, sink: str, engine: str, sql: str, *, table: str, operation: str, level: int, notes: list[str],
          mechanism: str = "query_builder"):
    site = o.make_site(f, node, sink, engine, sql, node, library=NAME, table=table, operation=operation,
                       confidence=o.CONFIDENCE[level], notes=notes)
    site.orm["mechanism"] = mechanism
    return site


class Ddl:
    def __init__(self, f, call: Node):
        self.f, self.call = f, call
        self.engine = o.engine_of(f)

    def q(self, name: str) -> str:
        return o.quote(self.engine, name)

    def run(self) -> list:
        fn = unwrap(self.call.child_by_field_name("function"))
        head = txt(fn.child_by_field_name("property"))
        a = self.call.child_by_field_name("arguments")
        args = [x for x in (a.named_children if a is not None else []) if x.type != "comment"]
        name = _str(args[0]) if args else None
        notes: list[str] = []
        level = 2
        table = self.q(name) if name else (mark_node(args[0]) if args else "")
        if not args:
            raise Skip("schema call without arguments")
        if not name:
            level = 1
            notes.append("table name chosen at run time")
        stmts: list[str] = []
        op = "ddl"
        if head in ("createTable", "createTableIfNotExists", "alterTable", "table"):
            cb = unwrap(args[1]) if len(args) > 1 else None
            if cb is None or cb.type not in ("arrow_function", "function_expression", "function"):
                raise Skip("schema callback not visible")
            params = cb.child_by_field_name("parameters") or cb.child_by_field_name("parameter")
            param = txt(params.named_children[0] if params is not None and params.named_children else params).split(":")[0].strip("() ")
            cols, pk, dropped, idx, other = _column_defs(self.f.rel, cb.child_by_field_name("body"), param)
            if head.startswith("create"):
                defs = [f"{self.q(c['name'])} {c['type']}" for c in cols]
                if pk:
                    defs.append("PRIMARY KEY (" + ", ".join(self.q(p) for p in pk) + ")")
                if not defs:
                    raise Skip("createTable with no column read")
                ine = " IF NOT EXISTS" if head == "createTableIfNotExists" else ""
                stmts.append(f"CREATE TABLE{ine} {table} ({', '.join(defs)})")
            else:
                acts = [f"ADD COLUMN {self.q(c['name'])} {c['type']}" if not c.get("alter")
                        else f"ALTER COLUMN {self.q(c['name'])} TYPE {c['type'].replace(' NOT NULL', '')}" for c in cols]
                acts += [f"DROP COLUMN {self.q(d)}" for d in dropped]
                acts += [x for x in other if " " in x]
                skipped = [x for x in other if " " not in x]
                if skipped:
                    notes.append("not translated: " + ", ".join(dict.fromkeys(skipped)))
                    level = min(level, 1)
                if acts:
                    stmts.append(f"ALTER TABLE {table} " + ", ".join(acts))
            for i in idx:
                stmts.append(f"CREATE {'UNIQUE ' if i['unique'] else ''}INDEX ON {table} (" + ", ".join(self.q(c) for c in i["columns"]) + ")")
            if not stmts:
                raise Skip("schema callback changes nothing that is read")
        elif head in ("dropTable", "dropTableIfExists"):
            stmts.append(f"DROP TABLE{' IF EXISTS' if head.endswith('IfExists') else ''} {table}")
        elif head == "renameTable" and len(args) > 1:
            to = _str(args[1])
            stmts.append(f"ALTER TABLE {table} RENAME TO {self.q(to) if to else mark_node(args[1])}")
        elif head == "hasTable":
            op = "select"
            stmts.append(f"SELECT * FROM information_schema.tables WHERE table_name = {o.value(args[0])}")
        elif head == "hasColumn" and len(args) > 1:
            op = "select"
            stmts.append(f"SELECT * FROM information_schema.columns WHERE table_name = {o.value(args[0])} AND column_name = {o.value(args[1])}")
        elif head == "raw":
            raise Skip("knex.schema.raw: the raw SQL is read by the string extractor")
        else:
            raise Skip(f"schema.{head} not translated")
        return [_site(self.f, self.call, txt(fn), self.engine, s, table=name or "", operation=op, level=level, notes=notes,
                      mechanism="query_builder") for s in stmts]


class Chain:
    """One builder chain (and the later calls on the variable that holds it)."""

    def __init__(self, f, base: Node, top: Node, nested: bool = False):
        self.f, self.base, self.top = f, base, top
        self.engine = o.engine_of(f)
        self.notes: list[str] = []
        self.level = 2
        self.table = ""
        self.table_sql = ""
        self.alias = ""
        self.op = "select"
        self.cols: list[str] = []
        self.distinct = False
        self.wheres: list[tuple[str, str]] = []       # (AND|OR, predicate)
        self.joins: list[str] = []
        self.order: list[str] = []
        self.group: list[str] = []
        self.having: list[tuple[str, str]] = []
        self.limit: str | None = None
        self.offset: str | None = None
        self.values: list[tuple[list[str], list[str]]] = []
        self.sets: list[str] = []
        self.returning: list[str] = []
        self.conflict: str = ""
        self.lock = ""
        self.ctes: list[str] = []
        self.nested = nested

    def q(self, name: str) -> str:
        return o.quote(self.engine, name)

    def lower(self, level: int, note: str) -> None:
        self.level = min(self.level, level)
        if note not in self.notes:
            self.notes.append(note)

    # -- names --------------------------------------------------------------------------------------------------
    def ident(self, text: str) -> str:
        """`users.id` -> "users"."id"; `name as n` -> "name" AS "n"; `*` stays."""
        m = re.match(r"^\s*(.+?)\s+as\s+([\w$]+)\s*$", text, re.I)
        if m:
            return f"{self.ident(m.group(1))} AS {self.q(m.group(2))}"
        return ".".join(p if p == "*" else self.q(p.strip()) for p in text.split("."))

    def name(self, node: Node | None) -> str:
        """A column or table argument: a string (or a constant) as an identifier, else a run-time part."""
        node = unwrap(node)
        s = _str(node)
        if s is None and node is not None and node.type in ("identifier", "member_expression", "template_string", "binary_expression"):
            try:
                r = self.f.resolve(node, self.top)
            except Exception:
                r = None
            if r is not None and r.text and "«" not in r.text and not r.dynamic and re.fullmatch(r"[\w$]+(?:\.[\w$]+)*(?:\.\*)?(?:\s+as\s+[\w$]+)?", r.text.strip(), re.I):
                s = r.text.strip()
        if s is not None:
            return self.ident(s)
        if node is not None and node.type == "call_expression":
            raw = self.raw(node)
            if raw is not None:
                return raw
        return mark_node(node)

    def table_name(self, node: Node | None) -> str:
        node = unwrap(node)
        s = _str(node)
        if s is None and node is not None and node.type == "object":
            pairs = [c for c in node.named_children if c.type == "pair"]
            if len(pairs) == 1 and _str(pairs[0].child_by_field_name("value")):
                alias = txt(pairs[0].child_by_field_name("key")).strip("'\"")
                t = _str(pairs[0].child_by_field_name("value"))
                self.table = self.table or t
                return f"{self.ident(t)} AS {self.q(alias)}"
        got = self.name(node)
        if "«" in got:
            sub = self.subquery(node)
            if sub is not None:
                return sub
            self.lower(1, "table chosen at run time")
        elif not self.table:
            self.table = got.split(" AS ")[0].replace('"', "").replace("`", "")
        return got

    # -- values -----------------------------------------------------------------------------------------------------
    def raw(self, node: Node | None) -> str | None:
        """knex.raw("... ? ...", [v]) / db.raw(...) as SQL text, or None when it is not a raw call."""
        node = unwrap(node)
        if node is None or node.type != "call_expression":
            return None
        fn = unwrap(node.child_by_field_name("function"))
        if fn is None or fn.type != "member_expression" or txt(fn.child_by_field_name("property")) != "raw":
            return None
        a = node.child_by_field_name("arguments")
        args = [x for x in (a.named_children if a is not None else []) if x.type != "comment"]
        if not args:
            return None
        return self.raw_text(args[0], args[1] if len(args) > 1 else None)

    def raw_text(self, sql_node: Node | None, bindings: Node | None) -> str:
        text = _str(sql_node)
        if text is None:
            try:
                r = self.f.resolve(sql_node, self.top)
            except Exception:
                r = None
            if r is None or not r.text:
                self.lower(1, "raw SQL fragment built at run time")
                return mark_node(sql_node)
            text = r.text
        items = o.array_items(bindings) if bindings is not None else None
        named = None
        if items is None and bindings is not None:
            obj = o.as_object(self.f, bindings, self.top)
            named = dict(obj.entries) if obj is not None else None
        out, i, k = [], 0, 0
        while i < len(text):
            if text.startswith("??", i):
                b = items[k] if items is not None and k < len(items) else None
                s = _str(b) if b is not None else None
                out.append(self.ident(s) if s else mark(txt(b) if b is not None else "identifier"))
                k, i = k + 1, i + 2
            elif text[i] == "?" and not text.startswith("?|", i) and not text.startswith("?&", i):
                b = items[k] if items is not None and k < len(items) else None
                out.append(o.value(b) if b is not None else mark("binding"))
                k, i = k + 1, i + 1
            elif text[i] == ":" and named is not None and re.match(r":(\w+)(:?)", text[i:]):
                mm = re.match(r":(\w+)(:?)", text[i:])
                v = named.get(mm.group(1))
                if mm.group(2):
                    s = _str(v)
                    out.append(self.ident(s) if s else mark(mm.group(1)))
                else:
                    out.append(o.value(v) if v is not None else mark(mm.group(1)))
                i += len(mm.group(0))
            else:
                out.append(text[i])
                i += 1
        return "".join(out)

    def val(self, node: Node | None) -> str:
        node = unwrap(node)
        if node is None:
            return "NULL"
        r = self.raw(node)
        if r is not None:
            return r
        sub = self.subquery(node)
        if sub is not None:
            return sub
        if node.type == "member_expression" and re.search(r"\.fn\.now$", txt(node.child_by_field_name("object")) + "." + txt(node.child_by_field_name("property"))):
            return "CURRENT_TIMESTAMP"
        if node.type == "call_expression" and re.search(r"\.fn\.now\s*\(", txt(node)):
            return "CURRENT_TIMESTAMP"
        if node.type == "call_expression" and re.search(r"\.ref\s*\(", txt(node)):
            a = node.child_by_field_name("arguments")
            args = [x for x in (a.named_children if a is not None else [])]
            s = _str(args[0]) if args else None
            return self.ident(s) if s else mark_node(node)
        return o.value(node)

    def subquery(self, node: Node | None) -> str | None:
        """A builder chain or a builder callback used as a value or a table: `(SELECT ...)`."""
        node = unwrap(node)
        if node is None:
            return None
        if node.type == "call_expression":
            base, steps = spine(node)
            fn = unwrap(node.child_by_field_name("function"))
            start = None
            if base is not None and _handle(txt(base)) and steps and steps[0][0] in STARTS:
                start = steps[0][2]
            elif fn is not None and fn.type in ("identifier", "member_expression") and _handle(txt(fn)):
                start = node
            elif base is not None and base.type == "call_expression" and _handle(txt(unwrap(base.child_by_field_name("function")))):
                start = base
            if start is None:
                return None
            sub = Chain(self.f, start, node, nested=True)
            sql = sub.statement(sub.steps())
            self.level = min(self.level, sub.level)
            self.notes += [n for n in sub.notes if n not in self.notes]
            alias = f" AS {self.q(sub.alias)}" if sub.alias else ""
            return f"({sql}){alias}"
        if node.type in ("arrow_function", "function_expression", "function"):
            sub = Chain(self.f, node, node, nested=True)
            steps = sub.callback_steps(node)
            if steps is None:
                return None
            sql = sub.statement(steps)
            self.level = min(self.level, sub.level)
            return f"({sql})"
        return None

    def in_list(self, node: Node | None) -> str:
        sub = self.subquery(node)
        if sub is not None:
            return sub[1:-1] if sub.startswith("(") and sub.endswith(")") else sub
        return o.in_list(node)

    # -- steps ------------------------------------------------------------------------------------------------------
    def steps(self) -> list[tuple[str, list[Node], Node]]:
        """The chain's steps from the base call on, then the later calls on the variable that holds it."""
        base_node, steps = spine(self.top)
        out: list[tuple[str, list[Node], Node]] = []
        fn = unwrap(self.base.child_by_field_name("function"))
        if fn is not None and (fn.type == "identifier" or (fn.type == "member_expression" and txt(fn.child_by_field_name("property")) not in STARTS)):
            a = self.base.child_by_field_name("arguments")
            out.append(("from", [x for x in (a.named_children if a is not None else []) if x.type != "comment"], self.base))
            idx = next((i for i, s in enumerate(steps) if s[2].id == self.base.id), -1)
            out += steps[idx + 1:]
        else:
            idx = next((i for i, s in enumerate(steps) if s[2].id == self.base.id), 0)
            out += steps[idx:]
        if not self.nested:
            out += self.later()
        return out

    def later(self) -> list[tuple[str, list[Node], Node]]:
        """`const q = knex("t")...; q.where(...); if (x) q.andWhere(...)`: the calls on `q` after the chain."""
        node = self.top
        p = node.parent
        while p is not None and p.type in o.UNWRAP:
            p = p.parent
        if p is None or p.type != "variable_declarator":
            return []
        name = txt(p.child_by_field_name("name"))
        func = next(iter(self.f._scopes(node)), None)
        if func is None or not re.fullmatch(r"[\w$]+", name):
            return []
        out = []
        stack = [func]
        budget = o.SETTINGS["orm_max_chain_statements"] * 50
        found: list[tuple[int, str, list[Node], Node, bool]] = []
        while stack and budget > 0:
            n = stack.pop()
            budget -= 1
            if n.end_byte <= p.end_byte:
                continue
            if n.type == "call_expression":
                base, steps = spine(n)
                if base is not None and base.type == "identifier" and txt(base) == name and steps:
                    cond = o._conditional_between(n, func)
                    for s in steps:
                        found.append((s[2].start_byte, s[0], s[1], s[2], cond))
                    continue
            if n is not func and n.type in o.FUNC_TYPES:
                continue
            stack.extend(n.children)
        found.sort(key=lambda x: x[0])
        builder = STARTS | set(JOINS) | {"andWhere", "orWhere", "whereIn", "whereNotIn", "whereNull", "whereNotNull", "whereRaw",
                                         "whereBetween", "whereLike", "whereILike", "whereExists", "whereNot", "orderBy",
                                         "groupBy", "having", "limit", "offset", "returning", "onConflict", "merge", "ignore",
                                         "forUpdate", "modify", "orderByRaw"}
        for _b, sname, args, call, cond in found:
            if sname in NO_OP or sname not in builder:
                continue
            if cond:
                if sname.startswith(("where", "andWhere", "orWhere", "whereIn", "orderBy", "limit", "offset", "join", "leftJoin",
                                     "select", "groupBy", "having", "orWhere")):
                    out.append(("__optional", [call], call))
                    continue
                self.lower(1, f"`{name}.{sname}` under a condition")
                continue
            out.append((sname, args, call))
        return out

    def callback_steps(self, fnode: Node) -> list[tuple[str, list[Node], Node]] | None:
        """The calls a builder callback makes on its parameter (or `this`), in order."""
        params = fnode.child_by_field_name("parameters") or fnode.child_by_field_name("parameter")
        names = {"this"}
        if params is not None:
            first = params.named_children[0] if params.named_children else (params if params.type == "identifier" else None)
            if first is not None:
                names.add(txt(first).split(":")[0].strip())
        body = fnode.child_by_field_name("body")
        if body is None:
            return None
        out: list[tuple[str, list[Node], Node]] = []
        found: list[tuple[int, str, list[Node], Node, bool]] = []
        stack = [body]
        while stack:
            n = stack.pop()
            if n.type == "call_expression":
                base, steps = spine(n)
                if base is not None and txt(base) in names and steps:
                    cond = o._conditional_between(n, fnode)
                    for s in steps:
                        found.append((s[2].start_byte, s[0], s[1], s[2], cond))
                    continue
            if n.type in o.FUNC_TYPES:
                continue
            stack.extend(n.children)
        found.sort(key=lambda x: x[0])
        for _b, sname, args, call, cond in found:
            if cond:
                out.append(("__optional", [call], call))
            else:
                out.append((sname, args, call))
        return out

    # -- where ------------------------------------------------------------------------------------------------------
    def group_from(self, fnode: Node) -> str:
        sub = Chain(self.f, fnode, fnode, nested=True)
        steps = sub.callback_steps(fnode)
        if steps is None:
            self.lower(1, "where callback not read")
            return mark_node(fnode)
        for s in steps:
            sub.apply(s)
        self.level = min(self.level, sub.level)
        self.notes += [n for n in sub.notes if n not in self.notes]
        if sub.joins and not sub.wheres:       # join(..., function () { this.on(...) })
            return " ".join(sub.joins)
        return "(" + sub.where_sql(sub.wheres) + ")" if sub.wheres else ""

    def where_args(self, kind: str, args: list[Node]) -> str:
        """One where predicate from a where / andWhere / orWhere / whereNot call."""
        if not args:
            return ""
        first = unwrap(args[0])
        if len(args) == 1:
            if first.type in ("arrow_function", "function_expression", "function"):
                return self.group_from(first)
            r = self.raw(first)
            if r is not None:
                return r
            obj = o.as_object(self.f, first, self.top)
            if obj is not None:
                preds = []
                for k, v in obj.entries:
                    if o.is_undefined(v):
                        continue
                    lit = o.literal(v)
                    uv = unwrap(v)
                    if lit == "NULL":
                        preds.append(f"{self.ident(k)} IS NULL")
                    elif uv is not None and uv.type == "array":
                        preds.append(f"{self.ident(k)} IN ({o.in_list(uv)})")
                    else:
                        preds.append(f"{self.ident(k)} = {self.val(v)}")
                preds += [mark(x) for x in obj.extra] + [mark("optional: " + t) for _k, _v, t in obj.maybe]
                return " AND ".join(preds)
            self.lower(1, "where object built at run time")
            return mark_node(first)
        col = self.name(first)
        if len(args) == 2:
            v = unwrap(args[1])
            if o.literal(v) == "NULL":
                return f"{col} IS NULL"
            return f"{col} = {self.val(v)}"
        op = _str(args[1])
        if op is None:
            return f"{col} {mark_node(args[1])} {self.val(args[2])}"
        op_u = op.strip().upper()
        if op_u in ("IN", "NOT IN"):
            return f"{col} {op_u} ({self.in_list(args[2])})"
        if o.literal(args[2]) == "NULL" and op_u in ("=", "IS", "!=", "<>", "IS NOT"):
            return f"{col} IS {'NOT ' if op_u in ('!=', '<>', 'IS NOT') else ''}NULL"
        if op_u not in ("=", "<>", "!=", "<", ">", "<=", ">=", "LIKE", "ILIKE", "NOT LIKE", "NOT ILIKE", "@>", "<@", "&&", "~",
                        "~*", "!~", "IS", "IS NOT", "?", "?|", "?&", "REGEXP", "SIMILAR TO"):
            return mark(f"{txt(args[0])} {op} {txt(args[2])}")
        return f"{col} {op_u} {self.val(args[2])}"

    def where_call(self, sname: str, args: list[Node]) -> tuple[str, str] | None:
        """(connector, predicate) for a where-family step, or None when the name is not one."""
        conn = "AND"
        name = sname
        if name.startswith("orWhere") or name.startswith("orHaving") or name in ("orOn",):
            conn, name = "OR", "where" + name[len("orWhere"):] if name.startswith("orWhere") else name
        elif name.startswith("andWhere"):
            name = "where" + name[len("andWhere"):]
        negate = False
        if name.startswith("whereNot") and name not in ("whereNotIn", "whereNotNull", "whereNotBetween", "whereNotExists",
                                                        "whereNotLike", "whereNotILike"):
            negate, name = True, "where" + name[len("whereNot"):]
        if name == "where":
            p = self.where_args("where", args)
        elif name in ("whereIn", "whereNotIn"):
            if len(args) < 2:
                return None
            cols = o.array_items(args[0])
            col = ("(" + ", ".join(self.name(c) for c in cols) + ")") if cols is not None else self.name(args[0])
            p = f"{col} {'NOT IN' if name == 'whereNotIn' else 'IN'} ({self.in_list(args[1])})"
        elif name in ("whereNull", "whereNotNull"):
            if not args:
                return None
            p = f"{self.name(args[0])} IS {'NOT ' if name == 'whereNotNull' else ''}NULL"
        elif name in ("whereBetween", "whereNotBetween"):
            if len(args) < 2:
                return None
            items = o.array_items(args[1])
            lo, hi = (self.val(items[0]), self.val(items[1])) if items and len(items) == 2 else (mark_node(args[1]), mark_node(args[1]))
            p = f"{self.name(args[0])} {'NOT ' if name == 'whereNotBetween' else ''}BETWEEN {lo} AND {hi}"
        elif name in ("whereLike", "whereILike", "whereNotLike", "whereNotILike"):
            if len(args) < 2:
                return None
            op = {"whereLike": "LIKE", "whereILike": "ILIKE", "whereNotLike": "NOT LIKE", "whereNotILike": "NOT ILIKE"}[name]
            p = f"{self.name(args[0])} {op} {self.val(args[1])}"
        elif name in ("whereRaw",):
            if not args:
                return None
            p = self.raw_text(args[0], args[1] if len(args) > 1 else None)
        elif name in ("whereExists", "whereNotExists"):
            if not args:
                return None
            sub = self.subquery(args[0])
            p = f"{'NOT ' if name == 'whereNotExists' else ''}EXISTS {sub if sub else '(' + mark_node(args[0]) + ')'}"
        elif name in ("whereColumn",):
            if len(args) == 2:
                p = f"{self.name(args[0])} = {self.name(args[1])}"
            elif len(args) == 3 and _str(args[1]):
                p = f"{self.name(args[0])} {_str(args[1])} {self.name(args[2])}"
            else:
                return None
        elif name.startswith("whereJson"):
            p = mark(f"{sname}({', '.join(txt(a) for a in args)})")
        else:
            return None
        if not p:
            return None
        return conn, ("NOT " + p if negate else p)

    def where_sql(self, preds: list[tuple[str, str]]) -> str:
        out = ""
        for i, (conn, p) in enumerate(preds):
            out += p if i == 0 else f" {conn} {p}"
        return out

    # -- one step -------------------------------------------------------------------------------------------------
    def apply(self, step: tuple[str, list[Node], Node]) -> None:
        sname, args, call = step
        if sname == "__optional":
            self.wheres.append(("AND", mark("optional: " + o.norm_expr(txt(args[0]))[:70])))
            self.lower(1, "parts of the chain added under a condition")
            return
        if sname in NO_OP:
            if sname == "as" and args and _str(args[0]):
                self.alias = _str(args[0])
            return
        w = self.where_call(sname, args)
        if w is not None:
            self.wheres.append(w)
            return
        if sname in ("on", "andOn", "orOn", "onIn", "onNull", "onNotNull", "andOnVal", "onVal", "orOnVal"):
            if len(args) >= 2:
                if sname in ("onIn",):
                    self.wheres.append(("AND", f"{self.name(args[0])} IN ({self.in_list(args[1])})"))
                elif sname in ("onNull", "onNotNull"):
                    self.wheres.append(("AND", f"{self.name(args[0])} IS {'NOT ' if sname == 'onNotNull' else ''}NULL"))
                else:
                    right = args[-1]
                    op = _str(args[1]) if len(args) == 3 else "="
                    rhs = self.val(right) if "Val" in sname else self.name(right)
                    self.wheres.append(("OR" if sname.startswith("or") else "AND", f"{self.name(args[0])} {op or '='} {rhs}"))
            return
        if sname in ("from", "table", "into", "queryBuilder"):
            if args:
                self.table_sql = self.table_name(args[0])
            return
        if sname in ("select", "column", "columns", "distinct", "distinctOn", "first", "pluck", "returning", "clearSelect"):
            if sname == "clearSelect":
                self.cols = []
                return
            items: list[Node] = []
            for a in args:
                arr = o.array_items(a)
                items += arr if arr is not None else [a]
            cols = []
            for it in items:
                u = unwrap(it)
                if u is not None and u.type == "object":
                    for c in u.named_children:
                        if c.type == "pair" and _str(c.child_by_field_name("value")):
                            cols.append(f"{self.ident(_str(c.child_by_field_name('value')))} AS {self.q(txt(c.child_by_field_name('key')).strip(chr(39) + chr(34)))}")
                    continue
                if u is not None and u.type in ("template_string", "binary_expression"):
                    named = self.name(it)          # `${Table}.col` or `${Table}.col as alias`: a column, once resolved
                    cols.append(named if "«" not in named else self.val(it))
                    continue
                cols.append(self.name(it) if _str(it) is not None or (u is not None and u.type in ("identifier", "member_expression")) else self.val(it))
            if sname == "returning":
                self.returning = cols
                return
            if sname == "first":
                self.limit = "1"
            if sname in ("distinct", "distinctOn"):
                self.distinct = True
            self.cols += cols
            return
        if sname in AGG:
            u = unwrap(args[0]) if args else None
            if u is None:
                expr = "*"
                alias = ""
            elif u.type == "object":
                pair = next((c for c in u.named_children if c.type == "pair"), None)
                expr = self.name(pair.child_by_field_name("value")) if pair is not None else "*"
                alias = txt(pair.child_by_field_name("key")).strip("'\"") if pair is not None else ""
            else:
                s = _str(u)
                m = re.match(r"^\s*(.+?)\s+as\s+([\w$]+)\s*$", s or "", re.I)
                expr = self.ident(m.group(1)) if m else (self.ident(s) if s else self.val(u))
                alias = m.group(2) if m else ""
            d = "DISTINCT " if "Distinct" in sname else ""
            self.cols.append(f"{AGG[sname]}({d}{expr})" + (f" AS {self.q(alias)}" if alias else ""))
            return
        if sname in JOINS:
            if not args:
                return
            target = self.table_name_join(args[0])
            kw = JOINS[sname]
            if sname == "crossJoin" or len(args) == 1:
                self.joins.append(f"{kw} {target}")
                return
            u = unwrap(args[1])
            if u is not None and u.type in ("arrow_function", "function_expression", "function"):
                on = self.group_from(u)
                on = on[1:-1] if on.startswith("(") and on.endswith(")") else on
                self.joins.append(f"{kw} {target} ON {on}" if on else f"{kw} {target}")
                return
            if len(args) == 2:
                self.joins.append(f"{kw} {target} ON {self.name(args[1])}")
            elif len(args) == 3:
                self.joins.append(f"{kw} {target} ON {self.name(args[1])} = {self.name(args[2])}")
            else:
                self.joins.append(f"{kw} {target} ON {self.name(args[1])} {_str(args[2]) or '='} {self.name(args[3])}")
            return
        if sname in ("joinRaw",):
            if args:
                self.joins.append(self.raw_text(args[0], args[1] if len(args) > 1 else None))
            return
        if sname in ("orderBy", "orderByRaw"):
            if not args:
                return
            if sname == "orderByRaw":
                self.order.append(self.raw_text(args[0], args[1] if len(args) > 1 else None))
                return
            arr = o.array_items(args[0])
            if arr is not None:
                for it in arr:
                    obj = o.as_object(self.f, it, self.top) if unwrap(it).type == "object" else None
                    if obj is not None:
                        d = _str(obj.get("order"))
                        self.order.append(self.name(obj.get("column")) + (f" {d.upper()}" if d else ""))
                    else:
                        self.order.append(self.name(it))
                return
            d = _str(args[1]) if len(args) > 1 else None
            if len(args) > 1 and d is None:
                self.order.append(f"{self.name(args[0])} {mark_node(args[1])}")
                self.lower(1, "sort direction chosen at run time")
                return
            self.order.append(self.name(args[0]) + (f" {d.upper()}" if d else ""))
            return
        if sname in ("groupBy", "groupByRaw"):
            if sname == "groupByRaw" and args:
                self.group.append(self.raw_text(args[0], args[1] if len(args) > 1 else None))
                return
            for a in args:
                arr = o.array_items(a)
                self.group += [self.name(x) for x in (arr if arr is not None else [a])]
            return
        if sname in ("having", "orHaving", "havingRaw", "andHaving", "havingIn", "havingNull", "havingNotNull"):
            if sname == "havingRaw" and args:
                self.having.append(("AND", self.raw_text(args[0], args[1] if len(args) > 1 else None)))
            elif sname == "havingIn" and len(args) == 2:
                self.having.append(("AND", f"{self.name(args[0])} IN ({self.in_list(args[1])})"))
            elif sname in ("havingNull", "havingNotNull") and args:
                self.having.append(("AND", f"{self.name(args[0])} IS {'NOT ' if 'Not' in sname else ''}NULL"))
            elif len(args) == 3:
                col = self.name(args[0]) if _str(args[0]) is not None else self.val(args[0])
                self.having.append(("OR" if sname == "orHaving" else "AND", f"{col} {_str(args[1]) or '='} {self.val(args[2])}"))
            elif len(args) == 2:
                self.having.append(("AND", f"{self.name(args[0])} = {self.val(args[1])}"))
            return
        if sname == "limit":
            self.limit = self.val(args[0]) if args else None
            return
        if sname == "offset":
            self.offset = self.val(args[0]) if args else None
            return
        if sname in ("insert", "upsert"):
            self.op = "insert"
            if args:
                self.insert_values(args[0])
            if len(args) > 1:
                r = o.array_items(args[1])
                self.returning = [self.name(x) for x in (r if r is not None else [args[1]])]
            if sname == "upsert":
                self.conflict = " ON CONFLICT DO UPDATE"
            return
        if sname == "update":
            self.op = "update"
            if len(args) >= 2 and _str(args[0]) is not None:
                self.sets.append(f"{self.ident(_str(args[0]))} = {self.val(args[1])}")
                return
            if args:
                obj = o.as_object(self.f, args[0], self.top)
                if obj is None:
                    self.lower(1, "columns set at run time")
                    self.sets.append(f"{mark_node(args[0])} = {mark('values')}")
                else:
                    self.sets += [f"{self.ident(k)} = {self.val(v)}" for k, v in obj.entries if not o.is_undefined(v)]
                    if obj.extra or obj.maybe:
                        self.lower(1, "columns set under a condition")
                        self.sets += [f"{mark(k)} = {mark(t)}" for k, _v, t in obj.maybe]
                if len(args) > 1:
                    r = o.array_items(args[1])
                    self.returning = [self.name(x) for x in (r if r is not None else [args[1]])]
            return
        if sname in ("del", "delete"):
            self.op = "delete"
            if args:
                r = o.array_items(args[0])
                self.returning = [self.name(x) for x in (r if r is not None else [args[0]])]
            return
        if sname in ("increment", "decrement"):
            self.op = "update"
            sign = "+" if sname == "increment" else "-"
            if args and unwrap(args[0]).type == "object":
                obj = o.as_object(self.f, args[0], self.top)
                for k, v in (obj.entries if obj else []):
                    self.sets.append(f"{self.ident(k)} = {self.ident(k)} {sign} {self.val(v)}")
            elif args:
                c = self.name(args[0])
                self.sets.append(f"{c} = {c} {sign} {self.val(args[1]) if len(args) > 1 else '1'}")
            return
        if sname == "onConflict":
            items = o.array_items(args[0]) if args else None
            cols = [self.name(x) for x in (items if items is not None else args)]
            self.conflict = f" ON CONFLICT ({', '.join(cols)})" if cols else " ON CONFLICT"
            return
        if sname == "merge":
            cols = []
            if args:
                items = o.array_items(args[0])
                if items is not None:
                    cols = [self.name(x) for x in items]
                else:
                    obj = o.as_object(self.f, args[0], self.top)
                    if obj is not None:
                        self.conflict += " DO UPDATE SET " + ", ".join(f"{self.ident(k)} = {self.val(v)}" for k, v in obj.entries)
                        return
            if not cols and self.values:
                cols = self.values[0][0]
            self.conflict += " DO UPDATE SET " + ", ".join(f"{c} = EXCLUDED.{c}" for c in cols) if cols else " DO UPDATE SET " + mark("merged columns") + " = " + mark("values")
            return
        if sname == "ignore":
            self.conflict += " DO NOTHING"
            return
        if sname in ("forUpdate", "forShare", "forNoKeyUpdate", "forKeyShare"):
            self.lock = {"forUpdate": " FOR UPDATE", "forShare": " FOR SHARE", "forNoKeyUpdate": " FOR NO KEY UPDATE",
                         "forKeyShare": " FOR KEY SHARE"}[sname]
            return
        if sname in ("with", "withRecursive", "withMaterialized"):
            if len(args) >= 2 and _str(args[0]):
                sub = self.subquery(args[-1])
                if sub is None:
                    r = self.raw(args[-1])
                    sub = f"({r})" if r else f"({mark_node(args[-1])})"
                self.ctes.append(f"{self.q(_str(args[0]))} AS {sub}")
            return
        if sname == "truncate":
            self.op = "truncate"
            return
        if sname in ("modify", "union", "unionAll", "intersect", "except", "fromRaw"):
            if sname == "fromRaw" and args:
                self.table_sql = self.raw_text(args[0], args[1] if len(args) > 1 else None)
                return
            self.wheres.append(("AND", mark(f"{sname}: " + ", ".join(o.norm_expr(txt(a)) for a in args)[:70])))
            self.lower(1, f"`{sname}` adds parts known at run time")
            return
        if sname in ("raw",):
            raise Skip("knex.raw statement: read by the string extractor")
        self.lower(1, f"`{sname}` not translated")

    def table_name_join(self, node: Node | None) -> str:
        keep = self.table
        got = self.table_name(node)
        self.table = keep or self.table
        return got

    def insert_values(self, node: Node) -> None:
        node = unwrap(node)
        items = o.array_items(node)
        rows = items if items is not None else [node]
        if items is not None and not items:
            return
        if items is not None and len(items) > 1:
            self.notes.append(f"{len(items)} rows")
        obj = o.as_object(self.f, rows[0], self.top)
        if obj is None:
            self.lower(0, "row object built at run time: columns not known")
            self.values.append(([mark(txt(node) + " columns")], [mark(txt(node))]))
            return
        cols = [self.ident(k) for k, v in obj.entries if not o.is_undefined(v)]
        vals = [self.val(v) for k, v in obj.entries if not o.is_undefined(v)]
        if obj.extra or obj.maybe:
            self.lower(1, "columns added at run time: " + ", ".join(list(obj.extra) + [k for k, _v, _t in obj.maybe])[:60])
        self.values.append((cols, vals))

    # -- the statement ------------------------------------------------------------------------------------------------
    def statement(self, steps: list[tuple[str, list[Node], Node]]) -> str:
        for s in steps:
            self.apply(s)
        table = self.table_sql or ""
        if not table:
            raise Skip("no table in the chain")
        with_ = ("WITH " + ", ".join(self.ctes) + " ") if self.ctes else ""
        where = (" WHERE " + self.where_sql(self.wheres)) if self.wheres else ""
        ret = (" RETURNING " + ", ".join(self.returning)) if self.returning and self.engine in ("postgres", "", "sqlite") else ""
        if self.op == "insert":
            if not self.values:
                raise Skip("insert without values")
            cols, vals = self.values[0]
            return f"{with_}INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join(vals)}){self.conflict}{ret}"
        if self.op == "update":
            if not self.sets:
                raise Skip("update without values")
            return f"{with_}UPDATE {table} SET {', '.join(self.sets)}{where}{ret}"
        if self.op == "delete":
            return f"{with_}DELETE FROM {table}{where}{ret}"
        if self.op == "truncate":
            return f"TRUNCATE {table}"
        sql = f"{with_}SELECT {'DISTINCT ' if self.distinct else ''}{', '.join(self.cols) or '*'} FROM {table}"
        if self.joins:
            sql += " " + " ".join(self.joins)
        sql += where
        if self.group:
            sql += " GROUP BY " + ", ".join(self.group)
        if self.having:
            sql += " HAVING " + self.where_sql(self.having)
        if self.order:
            sql += " ORDER BY " + ", ".join(self.order)
        if self.limit is not None:
            sql += f" LIMIT {self.limit}"
        if self.offset is not None:
            sql += f" OFFSET {self.offset}"
        return sql + self.lock

    def run(self) -> list:
        sql = self.statement(self.steps())
        fn = unwrap(self.base.child_by_field_name("function"))
        sink = txt(fn) if fn is not None else "knex"
        return [_site(self.f, self.top, sink, self.engine, sql, table=self.table, operation=self.op, level=self.level,
                      notes=self.notes)]
