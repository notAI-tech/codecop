"""Every filter and condition on a stored column, findable by the column (parsed, no model).

A value's record holds the filters that decide it; a filter that decides no value (a drill-down list, a statement's
plain WHERE, a guard on one row) would be invisible to `arch before <column>`. Each becomes a `filters` link from the
code unit to the store, with the column, the condition in SQL words and its `path:line`:
- a statement's WHERE terms (SQL and the ORM readers' statements);
- in code: the callback of `.filter` / `.find` / `.some` / `.every`, a comprehension's `if`, `filter(lambda ..)`,
  and the condition of an `if`, a ternary or a `while`, when it reads a field named as a column of a store.
"""

from __future__ import annotations

import os
import re

from .base import Source, app_sites, store_id
from .model import Map, at
from .slice import LANG_OF, _walk, cond_sql, functions, rules, text

FILTER_METHODS = {"filter", "find", "findIndex", "some", "every", "findLast", "partition"}
COND_TYPES = {"if_statement", "elif_clause", "ternary_expression", "conditional_expression", "while_statement", "if_clause"}
SKIP_PATH = re.compile(r"(?:^|/)(?:migrations?|generated|node_modules|dist|build|vendor|__generated__)/|\.d\.ts$|\.min\.js$")


def _owners(m: Map) -> dict[str, str]:
    """column name -> the store it belongs to (a table defined outside migrations first)."""
    owner: dict[str, str] = {}
    for s in m.of_type("store"):
        for c in s.get("columns") or []:
            if len(c) > 2 and c.lower() != "id" and (c not in owner or "migrat" in (m.things[owner[c]].get("at") or "")):
                owner[c] = s["id"]
    return owner


def _unit(m: Map, file: str, name: str, lo: int, hi: int) -> str:
    uid = m.id("unit", f"{file}#{name}")
    m.add({"id": uid, "type": "unit", "kind": "function", "name": name, "at": at(file, lo, hi), "found": "parsed"})
    return uid


def add_statement_filters(m: Map, inv: dict, src: Source) -> int:
    from sqlglot import exp

    from ..sqlinfo import conjuncts, parse_tree
    from .forms import WHERE_RX, Ctx, _qualify, _sql, _statement_place
    n = 0
    for s in app_sites(inv):
        if not s.get("sql") or s.get("statement") not in ("select", "update", "delete") or not s.get("parse_ok", True):
            continue
        if "of the parent rows" in s["sql"] or "rows above" in s["sql"]:
            continue          # a follow-up load of related rows: its WHERE is the join, not a filter
        tree, holes = parse_tree(s["sql"], s.get("engine") or "")
        if tree is None:
            continue
        place = _statement_place(s)
        ctx = Ctx(src, place[0], place[1], place[2], holes)
        wlo = next((n for n in range(place[1], place[2] + 1) if WHERE_RX.search(src.line(place[0], n))), None)
        fn = re.split(r"[.)]", s.get("symbol") or "")[-1].strip() or "statement"
        uid = _unit(m, s["file"], fn, s["line"], s.get("end_line") or s["line"])
        for sel in tree.find_all(exp.Select, exp.Update, exp.Delete):
            where = sel.args.get("where")
            if where is None:
                continue
            for term in conjuncts(where):
                t = _qualify(term, sel) if isinstance(sel, exp.Select) else term
                cols = [c for c in t.find_all(exp.Column) if not c.name.startswith("__qp")]
                if not cols:
                    continue
                expr = _sql(t, holes)
                for c in cols:
                    table = c.table or ((s.get("tables") or [""])[0])
                    if not table:
                        continue
                    m.link({"type": "filters", "from": uid, "to": store_id(m, table), "columns": [c.name], "expr": expr[:160],
                            "how": "statement", "at": ctx.cite(term, wlo), "found": "parsed"})
                    n += 1
    return n


def _members(node, src: bytes) -> list[str]:
    """Field names a condition reads (`o.isRefund`, `order.customer.id` -> customer, id; `x['total']` -> total)."""
    out = []
    for n in _walk(node):
        if n.type in ("member_expression", "attribute"):
            p = n.child_by_field_name("property") or n.child_by_field_name("attribute")
            if p is not None:
                out.append(text(p, src))
        elif n.type in ("subscript_expression", "subscript"):
            i = n.child_by_field_name("index") or n.child_by_field_name("subscript")
            if i is not None and i.type == "string":
                out.append(text(i, src).strip("'\""))
    return out


def _conditions(fnode, src: bytes):
    """(node, how) of every condition in a function: filter callbacks, comprehension ifs, if / ternary / while."""
    for n in _walk(fnode):
        if n.type in ("call_expression", "call"):
            fn = n.child_by_field_name("function")
            name = ""
            if fn is not None and fn.type in ("member_expression", "attribute"):
                p = fn.child_by_field_name("property") or fn.child_by_field_name("attribute")
                name = text(p, src) if p is not None else ""
            elif fn is not None and fn.type == "identifier":
                name = text(fn, src)
            if name in FILTER_METHODS:
                args = n.child_by_field_name("arguments")
                cb = args.named_children[0] if args is not None and args.named_children else None
                if cb is not None and cb.type in ("arrow_function", "function_expression", "function", "lambda"):
                    body = cb.child_by_field_name("body")
                    if body is not None:
                        yield body, "filter"
        elif n.type == "if_clause":
            yield n, "filter"
        elif n.type in COND_TYPES:
            c = n.child_by_field_name("condition")
            if c is None and n.type == "conditional_expression" and len(n.named_children) == 3:
                c = n.named_children[1]
            if c is not None:
                yield c, ("filter" if _continues(n) else "branch")


def _continues(n) -> bool:
    cons = n.child_by_field_name("consequence")
    kids = cons.named_children if cons is not None and cons.type in ("block", "statement_block") else ([cons] if cons is not None else [])
    return bool(kids) and kids[-1].type == "continue_statement"


def add_code_filters(m: Map, src: Source) -> int:
    owner = _owners(m)
    if not owner:
        return 0
    not_product = re.compile(rules()["seed"]["not_product"])
    from ..discover.base import is_test_path
    n = 0
    for rel in src.files:
        if not LANG_OF.get(os.path.splitext(rel)[1]) or is_test_path(rel) or SKIP_PATH.search(rel) or not_product.search(rel):
            continue
        try:
            data = (src.root / rel).read_bytes()
        except OSError:
            continue
        if len(data) > 400_000 or not any(c.encode() in data for c in owner):
            continue
        fs = sorted(functions(rel, data), key=lambda f: f.hi - f.lo)       # innermost function first
        seen: set[tuple[int, int]] = set()
        for f in fs:
            for cond, how in _conditions(f.node, data):
                if (cond.start_byte, cond.end_byte) in seen:
                    continue
                seen.add((cond.start_byte, cond.end_byte))
                cols = [c for c in dict.fromkeys(_members(cond, data)) if c in owner]
                if not cols:
                    continue
                expr = cond_sql(text(cond, data))
                if how == "filter" and cond.type != "if_clause" and _continues(cond.parent):
                    expr = f"NOT ({expr})"
                expr = re.sub(r"^if\s+", "", expr)[:160]
                uid = _unit(m, rel, f.qual, f.lo, f.hi)
                for c in cols:
                    m.link({"type": "filters", "from": uid, "to": owner[c], "columns": [c], "expr": expr, "how": how,
                            "at": at(rel, cond.start_point[0] + 1, cond.end_point[0] + 1), "found": "parsed"})
                    n += 1
    return n


def add(m: Map, inv: dict, src: Source) -> dict:
    return {"statement": add_statement_filters(m, inv, src), "code": add_code_filters(m, src)}
