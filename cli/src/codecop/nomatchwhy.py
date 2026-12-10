"""Which part of a statement no generated row satisfies, when it returns nothing and no row of its own can be found.

matchrow takes the parameters from one row the statement returns; when there is none, the statement stays "parameters
match no rows" and the reason is said here, part by part (PostgreSQL only): the first JOIN after which the FROM holds
no row, then every WHERE condition that names no parameter (a literal of the code, a comparison of two columns) that no
row of the FROM and JOINs keeps. A condition with a parameter is not tested: its value was drawn, the next run draws
another.
"""

from __future__ import annotations

import re

from .matchrow import MARK, PLACEHOLDER


def why(sb, sql: str, limit: int = 4) -> list[str]:
    """Up to `limit` plain sentences, each naming one part no row satisfies; [] when none is found or it cannot tell."""
    if getattr(sb, "engine", "postgres") != "postgres":
        return []
    import sqlglot
    from sqlglot import exp
    try:
        tree = sqlglot.parse_one(PLACEHOLDER.sub(lambda m: "'" + MARK.format(m.group(1)) + "'", sql), read="postgres")
    except Exception:       # noqa: BLE001
        return []
    frm = tree.args.get("from_") or tree.args.get("from") if isinstance(tree, exp.Select) else None
    if frm is None:
        return []

    refused: list[bool] = []

    def has_rows(q) -> bool | None:
        if refused:             # one probe already timed out or failed: the rest would cost as much and tell as little
            return None
        try:
            return bool(sb.rows(q.limit(1).sql(dialect="postgres"), {}))
        except Exception:       # noqa: BLE001 -- the sandbox refused it (or the time limit): cannot tell
            refused.append(True)
            return None
    out: list[str] = []
    joins = list(tree.args.get("joins") or [])
    base = exp.select("1").from_(frm.this.copy())
    if has_rows(base) is False:
        return [f"the table {frm.this.sql(dialect='postgres')} holds no row"]
    for j in joins:
        base = base.join(j.copy())
        if has_rows(base) is False:
            return [f"no row joins on {j.args.get('on').sql(dialect='postgres') if j.args.get('on') else j.sql(dialect='postgres')}"]
    w = tree.args.get("where")

    def conj(n):
        n = n.this if isinstance(n, exp.Paren) else n
        return conj(n.left) + conj(n.right) if isinstance(n, exp.And) else [n]
    for c in conj(w.this) if w is not None else []:
        if re.search(MARK.format(r"\w+"), c.sql()):
            continue
        if has_rows(base.copy().where(c.copy())) is False:
            out.append(f"no row has {c.sql(dialect='postgres')[:160]}")
            if len(out) >= limit:
                break
    return out
