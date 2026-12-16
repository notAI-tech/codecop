"""TypeScript ORM and query-builder calls turned into SQL sites: the shared part.

The libraries live in their own modules (`orm_ts_prisma`, `orm_ts_kysely`, `orm_ts_drizzle`, `orm_ts_typeorm`);
this file holds what they share: the limits (settings), SQL text helpers, the resolution of an argument to an
object literal (through local variables, spreads and later `where.x = y` assignments), the per-library
coverage counts, and the driver `Scan` that `typescript.extract` calls.

A synthesised site is a RawSite with `resolution: "orm"` and an `orm` object
`{library, model_or_table, operation, confidence, notes?}`. The SQL names real tables and columns; anything
decided at run time is a «run-time part» written so that the statement still parses (always in the place of an
identifier or a value). When the table or the operation cannot be told, no SQL is written: the call is counted
with the reason.
"""

from __future__ import annotations

import os
import re
from collections import Counter

from tree_sitter import Node

from .base import RawSite, trim

# ---- settings (`[discover]` in codecop.toml, applied by `configure`) ---------------------------------------------
DEFAULTS = {
    "orm_marker_chars": 2000,           # longest source expression kept inside one «run-time part»
    "orm_max_relation_depth": 12,       # nesting of include / relations followed from one call
    "orm_max_statements_per_call": 200,  # statements one call may yield (eager loading: one per relation level)
    "orm_max_object_depth": 6,          # variables / spreads followed while resolving one argument object
    "orm_max_chain_statements": 400,    # later statements of a function read for `qb = qb.where(...)`
    "orm_max_reasons": 12,              # reasons listed per library for calls not translated
}
SETTINGS = dict(DEFAULTS)


def configure(settings: dict | None) -> None:
    """Take the `orm_*` keys of `[discover]`; everything else keeps its default."""
    SETTINGS.clear()
    SETTINGS.update(DEFAULTS)
    for key in DEFAULTS:
        if settings and settings.get(key) is not None:
            SETTINGS[key] = int(settings[key])


UNWRAP = ("parenthesized_expression", "as_expression", "satisfies_expression", "non_null_expression",
          "await_expression", "type_assertion", "instantiation_expression")
CONDITIONAL_TYPES = ("if_statement", "ternary_expression", "switch_statement", "catch_clause", "for_statement",
                     "for_in_statement", "while_statement", "do_statement", "switch_case")
FUNC_TYPES = ("function_declaration", "generator_function_declaration", "function_expression", "function",
              "generator_function", "arrow_function", "method_definition")
CONFIDENCE = ("low", "medium", "high")


def txt(node: Node | None) -> str:
    return node.text.decode("utf-8", "replace") if node is not None else ""


def unwrap(node: Node | None) -> Node | None:
    while node is not None and node.type in UNWRAP and node.named_children:
        node = node.named_children[-1] if node.type == "type_assertion" else node.named_children[0]
    return node


_SPACE_IN = re.compile(r"(?<=[(\[{])\s+|\s+(?=[)\]},;])|,\s*(?=[)\]}])")


def norm_expr(text: str) -> str:
    """Source text with its formatting taken out: line breaks, indentation, padding inside brackets, trailing
    commas. Two layouts of one expression give one text, so a site's fingerprint does not move with a formatter."""
    text = " ".join(text.split())
    return _SPACE_IN.sub("", text)


def mark(text: str) -> str:
    """A «run-time part» holding the source expression."""
    return "«" + trim(norm_expr(text), SETTINGS["orm_marker_chars"]).replace("»", ">").replace("«", "<") + "»"


def mark_node(node: Node | None) -> str:
    return mark(txt(node))


def quote(engine: str, name: str) -> str:
    if name.startswith("«"):
        return name
    if engine == "mysql":
        return "`" + name.replace("`", "``") + "`"
    return '"' + name.replace('"', '""') + '"'


def qname(engine: str, dotted: str) -> str:
    """`schema.table` or `table.column` quoted part by part; `*` stays."""
    return ".".join(p if p == "*" else quote(engine, p) for p in dotted.split(".") if p)


def string_value(node: Node | None) -> str | None:
    """The text of a string literal or of a template literal with no substitution; None otherwise."""
    node = unwrap(node)
    if node is None:
        return None
    if node.type == "string":
        from .typescript import decode_string
        return decode_string(node)
    if node.type == "template_string" and not any(c.type == "template_substitution" for c in node.children):
        from .typescript import decode_string
        return decode_string(node)
    return None


def sql_string(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def literal(node: Node | None) -> str | None:
    """A literal as SQL (`'a'`, `3`, `TRUE`, `NULL`), or None when the node is not a literal."""
    node = unwrap(node)
    if node is None:
        return None
    t = node.type
    s = string_value(node)
    if s is not None:
        return sql_string(s)
    if t == "number":
        return txt(node).replace("_", "")
    if t == "unary_expression" and txt(node)[:1] == "-" and node.named_children and node.named_children[0].type == "number":
        return "-" + txt(node.named_children[0])
    if t in ("true", "false"):
        return t.upper()
    if t == "null":
        return "NULL"
    return None


def value(node: Node | None) -> str:
    """A value as SQL: the literal, or a «run-time part» with the expression."""
    got = literal(node)
    return got if got is not None else mark_node(unwrap(node) or node)


def is_undefined(node: Node | None) -> bool:
    node = unwrap(node)
    return node is not None and node.type in ("undefined", "identifier") and txt(node) == "undefined"


def in_list(node: Node | None) -> str:
    """The inside of `IN (...)`: literal elements when the array is written out, else one run-time part."""
    node = unwrap(node)
    if node is not None and node.type == "array":
        items = [c for c in node.named_children if c.type != "comment"]
        if items and all(c.type != "spread_element" for c in items):
            return ", ".join(value(c) for c in items)
        if not items:
            return "NULL"
    return mark_node(node)


# ---- objects ------------------------------------------------------------------------------------------------

class Obj:
    """An argument resolved to an object literal: its entries in source order and the parts only known at run
    time (spreads that are not literals, computed keys, properties assigned later under a condition)."""

    __slots__ = ("entries", "extra", "maybe", "f")

    def __init__(self, f):
        self.entries: list[tuple[str, Node]] = []
        self.extra: list[str] = []
        self.maybe: list[tuple[str, Node, str]] = []    # (key, value, source text) assigned later under a condition
        self.f = f

    def get(self, key: str) -> Node | None:
        hit = None
        for k, v in self.entries:
            if k == key:
                hit = v
        return hit

    def keys(self) -> list[str]:
        return list(dict.fromkeys(k for k, _ in self.entries))


def _conditional_between(node: Node, stop: Node | None) -> bool:
    """Is `node` inside an if / loop / ternary that does not also hold `stop`'s scope?"""
    n = node.parent
    while n is not None and n is not stop:
        if n.type in CONDITIONAL_TYPES:
            return True
        if n.type in FUNC_TYPES or n.type == "program":
            return False
        n = n.parent
    return False


def conditional_spread(f, node: Node, at: Node | None, depth: int = 0) -> list[tuple[str, Node]] | None:
    """The entries an object spread adds only under a condition: `c ? { k: v } : {}` (or the reverse), `c && { k: v }`.
    None when the spread is not of that shape."""
    if node.type == "ternary_expression":
        a = as_object(f, node.child_by_field_name("consequence"), at, depth + 1)
        b = as_object(f, node.child_by_field_name("alternative"), at, depth + 1)
        if a is None or b is None or a.extra or b.extra:
            return None
        if not b.entries:
            return a.entries
        if not a.entries:
            return b.entries
        return None
    if node.type == "binary_expression" and txt(node.child_by_field_name("operator")) == "&&":
        a = as_object(f, node.child_by_field_name("right"), at, depth + 1)
        return a.entries if a is not None and not a.extra else None
    return None


def as_object(f, node: Node | None, at: Node | None, depth: int = 0) -> Obj | None:
    """The object literal an expression stands for: a literal, or a `const` bound to one (with the properties
    assigned to it before `at`). None when it is not an object literal that can be read here."""
    node = unwrap(node)
    if node is None or depth > SETTINGS["orm_max_object_depth"]:
        return None
    if node.type == "object":
        out = Obj(f)
        for c in node.named_children:
            if c.type == "pair":
                k, v = c.child_by_field_name("key"), c.child_by_field_name("value")
                if k is None or v is None:
                    continue
                if k.type == "computed_property_name":
                    out.extra.append(txt(c))
                else:
                    key = string_value(k)
                    out.entries.append((key if key is not None else txt(k), v))
            elif c.type == "shorthand_property_identifier":
                out.entries.append((txt(c), c))
            elif c.type == "spread_element":
                inner = unwrap(c.named_children[0]) if c.named_children else None
                sub = as_object(f, inner, at, depth + 1) if inner is not None and inner.type in ("object", "identifier") else None
                if sub is not None:
                    out.entries.extend(sub.entries)
                    out.extra.extend(sub.extra)
                    out.maybe.extend(sub.maybe)
                else:
                    out.extra.append("..." + txt(inner))
            elif c.type == "method_definition":
                out.extra.append(txt(c.child_by_field_name("name")) + "()")
        return out
    if node.type in ("identifier", "shorthand_property_identifier"):
        name = txt(node)
        anchor = at or node
        try:
            decl = f._decl(name, anchor)
        except Exception:
            decl = None
        if decl is None:
            return None
        first, _later, branched = decl
        if branched or first.type != "variable_declarator":
            return None
        val = unwrap(first.child_by_field_name("value"))
        if val is None or val.type != "object" or val.start_byte <= node.start_byte <= val.end_byte:
            return None
        out = as_object(f, val, first, depth + 1)
        if out is None:
            return None
        # `where.status = status` between the declaration and the call
        scope = first.parent
        while scope is not None and scope.type not in FUNC_TYPES and scope.type != "program":
            scope = scope.parent
        if scope is not None and anchor.start_byte > first.end_byte:
            budget = SETTINGS["orm_max_chain_statements"] * 50
            stack = [scope]
            while stack and budget > 0:
                n = stack.pop()
                budget -= 1
                if n.end_byte < first.end_byte or n.start_byte > anchor.start_byte:
                    continue
                if n.type in ("assignment_expression", "augmented_assignment_expression"):
                    left = n.child_by_field_name("left")
                    if left is not None and left.type in ("member_expression", "subscript_expression") and \
                            txt(left.child_by_field_name("object")) == name and n.start_byte > first.end_byte:
                        prop = left.child_by_field_name("property")
                        right = n.child_by_field_name("right")
                        if left.type == "member_expression" and prop is not None and right is not None \
                                and n.type == "assignment_expression":
                            if _conditional_between(n, scope):
                                out.maybe.append((txt(prop), right, txt(n)))
                            else:
                                out.entries.append((txt(prop), right))
                        else:
                            out.extra.append(txt(n))
                        continue
                if n is not scope and n.type in FUNC_TYPES:
                    continue
                stack.extend(reversed(n.children))
        return out
    return None


def array_items(node: Node | None) -> list[Node] | None:
    """The elements of an array literal, or None when the node is not one (or holds a spread)."""
    node = unwrap(node)
    if node is None or node.type != "array":
        return None
    items = [c for c in node.named_children if c.type != "comment"]
    if any(c.type == "spread_element" for c in items):
        return None
    return items


def typed_template(f, node: Node) -> tuple[str, str] | None:
    """sql<T>`...` (which the grammar reads as `sql < T > template`): (resolved text, alias of a trailing .as())."""
    text = txt(node)
    if not re.match(r"^\(?\s*sql\s*<", text):
        return None
    stack = [node]
    tpl = None
    while stack:
        n = stack.pop()
        if n.type == "template_string":
            tpl = n
            break
        stack.extend(reversed(n.children))
    if tpl is None:
        return None
    try:
        res = f._template(tpl, tpl, 0, tagged=True)
    except Exception:
        return None
    if res is None or not res.text.strip():
        return None
    m = re.search(r"`\s*\)?\s*\.as\(\s*['\"]([\w$]+)['\"]\s*\)\s*$", text)
    return res.text.strip(), (m.group(1) if m else "")


def list_items(f, node: Node | None, at: Node) -> tuple[list[Node], list[Node]] | None:
    """A list held in a name: (its elements with the unconditional `.push(...)` after it, the conditional pushes).
    None when the name is not bound to an array literal here."""
    node = unwrap(node)
    if node is None or node.type != "identifier":
        return None
    name = txt(node)
    try:
        decl = f._decl(name, at)
    except Exception:
        decl = None
    if decl is None or decl[2] or decl[0].type != "variable_declarator":
        return None
    value = unwrap(decl[0].child_by_field_name("value"))
    if value is None or value.type != "array" or any(c.type == "spread_element" for c in value.named_children):
        return None
    sure = [c for c in value.named_children if c.type != "comment"]
    maybe: list[Node] = []
    scope = decl[0].parent
    while scope is not None and scope.type not in FUNC_TYPES and scope.type != "program":
        scope = scope.parent
    if scope is None:
        return sure, maybe
    budget = SETTINGS["orm_max_chain_statements"] * 50
    stack = [scope]
    while stack and budget > 0:
        n = stack.pop()
        budget -= 1
        if n.end_byte < decl[0].end_byte or n.start_byte > at.start_byte:
            continue
        if n.type == "call_expression" and n.start_byte > decl[0].end_byte:
            fn = unwrap(n.child_by_field_name("function"))
            if fn is not None and fn.type == "member_expression" and txt(fn.child_by_field_name("object")) == name \
                    and txt(fn.child_by_field_name("property")) == "push":
                args = n.child_by_field_name("arguments")
                items = [a for a in args.named_children if a.type != "comment"] if args is not None else []
                (maybe if _conditional_between(n, scope) else sure).extend(items)
                continue
        if n is not scope and n.type in FUNC_TYPES:
            continue
        stack.extend(reversed(n.children))
    return sure, maybe


def callback_body(node: Node | None) -> Node | None:
    """The expression an arrow function returns: `(x) => expr`, `(x) => { return expr }`, `(x) => (expr)`."""
    node = unwrap(node)
    if node is None or node.type not in ("arrow_function", "function_expression", "function"):
        return None
    body = node.child_by_field_name("body")
    if body is None:
        return None
    if body.type != "statement_block":
        return unwrap(body)
    returns = [c for c in body.named_children if c.type == "return_statement"]
    if len(returns) == 1 and returns[0].named_children:
        return unwrap(returns[0].named_children[0])
    return None


# ---- coverage -----------------------------------------------------------------------------------------------

class Stats:
    """Per library: calls seen, calls translated, sites written, and why the others were not translated."""

    def __init__(self):
        self.seen: Counter[str] = Counter()
        self.done: Counter[str] = Counter()
        self.sites: Counter[str] = Counter()
        self.reasons: dict[str, Counter[str]] = {}
        self.missed: list[dict] = []        # every call not translated: library, file, line, reason

    def see(self, lib: str, test: bool) -> None:
        self.seen[(lib, test)] += 1

    def ok(self, lib: str, test: bool, sites: int) -> None:
        self.done[(lib, test)] += 1
        self.sites[(lib, test)] += sites

    def miss(self, lib: str, test: bool, reason: str, rel: str = "", line: int = 0) -> None:
        self.reasons.setdefault((lib, test), Counter())[reason] += 1
        self.missed.append({"library": lib, "file": rel, "line": line, "reason": reason, "is_test": test})

    def summary(self) -> dict:
        out: dict = {}
        for (lib, test), n in sorted(self.seen.items()):
            key = "in_tests" if test else "app"
            row = out.setdefault(lib, {})
            done = self.done.get((lib, test), 0)
            row[key] = {
                "calls_seen": n, "calls_translated": done, "sites": self.sites.get((lib, test), 0),
                "calls_not_translated": n - done,
                "share_translated": round(done / n, 3) if n else 0.0,
                "not_translated_reasons": dict(self.reasons.get((lib, test), Counter()).most_common(SETTINGS["orm_max_reasons"])),
                "examples": {r: next((f"{m['file']}:{m['line']}" for m in self.missed
                                       if m["library"] == lib and m["is_test"] == test and m["reason"] == r), "")
                             for r in self.reasons.get((lib, test), ())},
            }
        return out


def engine_of(f) -> str:
    """The engine of a file that talks to a relational store through an ORM or a builder: its own imports, else the
    one relational driver its package depends on."""
    return f.file_engine() or f.ctx.package_engine(f.rel, relational=True)


def engine_of_builder(f) -> str:
    """The engine of a file that uses a builder which speaks any dialect (Kysely is also used to write ClickHouse
    SQL): the one engine its imports name, else the one engine its package depends on, else unknown, which
    leaves the statement to the usual evidence (receiver, tables, project default)."""
    named = getattr(f, "_import_engines", set())
    if len(named) == 1:
        return next(iter(named))
    return "" if named else f.ctx.package_engine(f.rel, relational=False)


def make_site(f, node: Node, sink: str, engine: str, sql: str, expr: Node | None, *, library: str, table: str,
              operation: str, confidence: str = "high", notes: list[str] | None = None) -> RawSite:
    orm = {"library": library, "model_or_table": table, "operation": operation, "confidence": confidence}
    if notes:
        orm["notes"] = "; ".join(dict.fromkeys(notes))
    return RawSite(
        file=f.rel, line=node.start_point[0] + 1, end_line=node.end_point[0] + 1, language="typescript", kind="call",
        sink=trim(re.sub(r"\s+", "", sink), 80), symbol=f.symbol(node), sql=sql, resolution="orm",
        expr=trim(norm_expr(txt(expr))) if expr is not None else "", in_loop=f.in_loop(node),
        engine_hint=engine, is_test=f.test, known_sink=True, orm=orm,
    )


LAST_MISSED: list[dict] = []     # the calls of the last run that were not translated (for measuring recall)


# ---- driver -------------------------------------------------------------------------------------------------

class Scan:
    """What `typescript.extract` drives: `offer` every source file it reads, then `sites()` and `summary()`."""

    def __init__(self, ctx, root, files):
        import importlib
        self.ctx, self.root = ctx, root
        self.stats = Stats()
        self.wanted: dict[str, set[str]] = {}
        self.libs = []
        self.errors = 0
        for name in ("prisma", "kysely", "drizzle", "typeorm", "sequelize", "knex", "supabase", "mongoose", "redbean"):
            try:
                mod = importlib.import_module(f"{__package__}.orm_ts_{name}")
                lib = mod.Library(ctx, root, files, self.stats)
            except ModuleNotFoundError:
                continue
            except Exception:           # one odd schema must not stop the inventory
                if os.environ.get("CODECOP_ORM_DEBUG"):
                    raise
                self.errors += 1
                continue
            if lib.active:
                self.libs.append(lib)

    def offer(self, rel: str, src: bytes, deps: frozenset[str]) -> None:
        for lib in self.libs:
            if lib.wants(rel, src, deps):
                self.wanted.setdefault(rel, set()).add(lib.name)

    def sites(self) -> list[RawSite]:
        out: list[RawSite] = []
        for lib in self.libs:
            try:
                lib.prepare(self.wanted)
            except Exception:
                self.errors += 1
        for rel in sorted(self.wanted):
            f = self.ctx.file(rel)
            if f is None:
                continue
            for lib in self.libs:
                if lib.name not in self.wanted[rel]:
                    continue
                try:
                    out.extend(lib.sites(f))
                except Exception:       # one odd file must not stop the inventory
                    if os.environ.get("CODECOP_ORM_DEBUG"):
                        raise
                    self.errors += 1
        return out

    def summary(self) -> dict:
        LAST_MISSED[:] = self.stats.missed
        return {"orm": self.stats.summary(), "orm_errors": self.errors}
