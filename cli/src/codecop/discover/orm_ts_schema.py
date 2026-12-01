"""Tables that TypeScript projects define through a builder: Kysely's `db.schema.createTable(...)`,
`alterTable(...).addColumn(...)` and `createIndex(...).on(...)` (migrations written in TypeScript).

`schema_ts.find_tables` offers every source file that mentions one of those calls; `tables()` returns the
result with the columns added by later `alterTable` calls and the indexes attached. A `down()` function undoes
a migration and is not read.
"""

from __future__ import annotations

from tree_sitter import Node, Parser

from . import orm_ts as o
from .orm_ts import txt, unwrap

HEADS = ("createTable", "alterTable", "createIndex")
TRIGGER = (b"createTable(", b"alterTable(", b"createIndex(")


def spine(node: Node | None) -> tuple[Node | None, list[tuple[str, list[Node], Node]]]:
    """A call chain `base.a(x).b(y)` as (base, [(a, [x], call), (b, [y], call)])."""
    steps: list[tuple[str, list[Node], Node]] = []
    cur = unwrap(node)
    while cur is not None and cur.type == "call_expression":
        fn = unwrap(cur.child_by_field_name("function"))
        args = cur.child_by_field_name("arguments")
        if fn is None or fn.type != "member_expression" or args is None or args.type != "arguments":
            break
        steps.append((txt(fn.child_by_field_name("property")), [a for a in args.named_children if a.type != "comment"], cur))
        cur = unwrap(fn.child_by_field_name("object"))
    steps.reverse()
    return cur, steps


def climb(call: Node) -> Node:
    """The outermost call of the chain a call starts: `x.a()` -> `x.a().b().c()`."""
    cur = call
    while True:
        p = cur.parent
        while p is not None and p.type in ("parenthesized_expression", "non_null_expression"):
            cur, p = p, p.parent
        if p is None or p.type != "member_expression" or p.child_by_field_name("object") is None or \
                p.child_by_field_name("object").id != cur.id:
            return cur
        pp = p.parent
        if pp is None or pp.type != "call_expression" or pp.child_by_field_name("function").id != p.id:
            return cur
        cur = pp


def in_down(node: Node) -> bool:
    n = node.parent
    while n is not None:
        if n.type in o.FUNC_TYPES:
            from .typescript import func_name
            if func_name(n) in ("down", "rollback"):
                return True
        n = n.parent
    return False


class KyselySchema:
    def __init__(self):
        self.created: list[tuple[str, int, str, list[dict], list[str], list[dict]]] = []   # file, line, table, columns, pk, indexes
        self.altered: list[tuple[str, str, list[dict], list[str]]] = []                # file, table, added columns, dropped
        self.indexes: list[tuple[str, str, dict]] = []                                 # file, table, index

    @staticmethod
    def wants(src: bytes) -> bool:
        return any(t in src for t in TRIGGER) and (b"schema" in src)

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
            if fn is None or fn.type != "member_expression" or txt(fn.child_by_field_name("property")) not in HEADS:
                continue
            head = txt(fn.child_by_field_name("property"))
            args = n.child_by_field_name("arguments")
            first = args.named_children[0] if args is not None and args.named_children else None
            name = o.string_value(first)
            if name is None or in_down(n):
                continue
            _base, steps = spine(climb(n))
            names = [s[0] for s in steps]
            at = names.index(head) if head in names else 0
            steps = steps[at + 1:]
            if head == "createIndex":
                table, cols, unique = None, [], False
                for sname, sargs, _ in steps:
                    if sname == "on" and sargs:
                        table = o.string_value(sargs[0])
                    elif sname == "column" and sargs:
                        c = o.string_value(sargs[0])
                        cols += [c] if c else []
                    elif sname == "columns" and sargs:
                        cols += [c for c in (o.string_value(i) for i in (o.array_items(sargs[0]) or [])) if c]
                    elif sname == "unique":
                        unique = True
                if table and cols:
                    self.indexes.append((rel, table, {"name": name, "columns": [c.split(" ")[0] for c in cols], "unique": unique}))
                continue
            columns, pk, indexes, dropped = [], [], [], []
            for sname, sargs, _ in steps:
                if sname == "addColumn" and sargs:
                    cname = o.string_value(sargs[0])
                    if not cname:
                        continue
                    ctype = o.string_value(sargs[1]) if len(sargs) > 1 else None
                    if ctype is None and len(sargs) > 1:
                        ctype = o.norm_expr(txt(sargs[1]))[:60]
                    mods = txt(sargs[2]) if len(sargs) > 2 else ""
                    columns.append({"name": cname, "type": (ctype or "") + (" NOT NULL" if "notNull" in mods or "primaryKey" in mods else "")})
                    if "primaryKey" in mods:
                        pk.append(cname)
                    if ".unique(" in mods:
                        indexes.append({"name": "", "columns": [cname], "unique": True})
                elif sname in ("addPrimaryKeyConstraint", "addUniqueConstraint") and len(sargs) > 1:
                    cols = [c for c in (o.string_value(i) for i in (o.array_items(sargs[1]) or [])) if c]
                    if sname == "addPrimaryKeyConstraint":
                        pk = cols
                    elif cols:
                        indexes.append({"name": o.string_value(sargs[0]) or "", "columns": cols, "unique": True})
                elif sname == "dropColumn" and sargs:
                    c = o.string_value(sargs[0])
                    dropped += [c] if c else []
            if head == "createTable" and columns:
                self.created.append((rel, n.start_point[0] + 1, name, columns, pk, indexes))
            elif head == "alterTable" and (columns or dropped):
                self.altered.append((rel, name, columns, dropped))

    def tables(self) -> list:
        from .schema_ts import TsTable

        def near(rel: str, cands: list) -> object | None:
            """The table of that name defined nearest to a file (most path in common)."""
            best, score = None, -1
            for t, trel in cands:
                a, b = rel.split("/"), trel.split("/")
                common = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
                if common > score:
                    best, score = t, common
            return best

        by_name: dict[str, list] = {}
        out = []
        for rel, line, name, columns, pk, indexes in self.created:
            t = TsTable(name=name, defined_at=[f"{rel}:{line}"], columns=[dict(c) for c in columns],
                        primary_key=", ".join(pk), indexes=[dict(i) for i in indexes])
            by_name.setdefault(name, []).append((t, rel))
            out.append(t)
        for rel, name, columns, dropped in sorted(self.altered, key=lambda a: a[0]):
            t = near(rel, by_name.get(name, []))
            if t is None:
                continue
            have = {c["name"] for c in t.columns}
            t.columns += [dict(c) for c in columns if c["name"] not in have]
            t.columns = [c for c in t.columns if c["name"] not in dropped]
        for rel, name, index in self.indexes:
            t = near(rel, by_name.get(name, []))
            if t is not None and index not in t.indexes:
                t.indexes.append(index)
        return out
