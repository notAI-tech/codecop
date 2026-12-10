"""Whether a statement's filter implies a partial index's predicate, so the index can serve it.

A partial index (`... WHERE status = 'pending'`) holds only the rows its predicate keeps. A statement on that table whose
WHERE has every conjunct of the predicate (the same column compared with the same constant, `IS NULL`, an `IN` list that
is a subset of the index's) reads through it; one that reads other rows (every status) cannot. Text rules over the parsed
statement (sqlglot, PostgreSQL); anything not understood is "not implied", so nothing is called served on a guess.
"""

from __future__ import annotations

import re

import sqlglot
from sqlglot import exp


def _conjuncts(node) -> list:
    if node is None:
        return []
    if isinstance(node, exp.Paren):
        return _conjuncts(node.this)
    if isinstance(node, exp.And):
        return _conjuncts(node.left) + _conjuncts(node.right)
    return [node]


def _norm(node) -> tuple | None:
    """(column, op, values) of a simple comparison of a column with constants, else None."""
    if isinstance(node, exp.Paren):
        return _norm(node.this)
    col = node.this if isinstance(node, (exp.EQ, exp.Is, exp.In)) else None
    if isinstance(node, exp.EQ) and isinstance(node.expression, exp.Column) and not isinstance(node.this, exp.Column):
        col, other = node.expression, node.this
    else:
        other = getattr(node, "expression", None)
    if not isinstance(col, exp.Column):
        return None
    name = col.name.lower()
    if isinstance(node, exp.Is) and isinstance(other, exp.Null):
        return (name, "is_null", ())
    if isinstance(node, exp.Not) or not isinstance(node, (exp.EQ, exp.In)):
        return None
    vals = node.expressions if isinstance(node, exp.In) else [other]
    if not vals or not all(isinstance(v, (exp.Literal, exp.Boolean)) for v in vals):
        return None
    return (name, "in", tuple(sorted(v.sql().lower() for v in vals)))


def _where_of(tree, table: str) -> list:
    """The conjuncts of every WHERE in the statement that reads `table` in its own FROM or JOIN."""
    out = []
    for sel in tree.find_all(exp.Select, exp.Update, exp.Delete):
        names = {t.name.lower() for t in sel.find_all(exp.Table) if t.find_ancestor(exp.Select, exp.Update, exp.Delete) is sel}
        if table in names and sel.args.get("where") is not None:
            out += _conjuncts(sel.args["where"].this)
    return out


def implied(sql: str, table: str, where: str) -> bool:
    """True when the statement's filter on `table` holds every conjunct of the partial index predicate `where`."""
    if not sql or not where:
        return False
    table = str(table).replace('"', "").split(".")[-1].lower()
    try:
        tree = sqlglot.parse_one(re.sub(r"(?m)^\s*--.*$", "", sql), read="postgres")
        pred = sqlglot.parse_one(f"SELECT 1 WHERE {where}", read="postgres").args["where"].this
    except Exception:       # noqa: BLE001 -- not understood: not implied
        return False
    have = [x for x in (_norm(c) for c in _where_of(tree, table)) if x]
    for c in _conjuncts(pred):
        want = _norm(c)
        if want is None:
            return False
        ok = any(h[0] == want[0] and (h == want or (h[1] == want[1] == "in" and set(h[2]) <= set(want[2]))) for h in have)
        if not ok:
            return False
    return True
