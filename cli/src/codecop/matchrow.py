"""Parameter values drawn from one row the statement can return, when the values drawn column by column match no row.

Each equality parameter of a statement gets a value its own column holds in the generated data. Across a join (or two
filters on one table) those values need not meet on one row: the statement then returns nothing, so no variant or index
can show it returns the same rows ("sameness not shown"), and a plain index that would serve it stays "no fix yet".

`matched` asks the sandbox for one row of the statement's own FROM and JOINs that its other conditions keep, and takes
every equality parameter's value from that row (`SELECT a.c AS v1, ... FROM <same> WHERE <the rest> LIMIT 1`). PostgreSQL
and SQLite. A statement it cannot rewrite (not a SELECT, a parameter outside a top-level `col = param`) keeps its values.
"""

from __future__ import annotations

import re

PLACEHOLDER = re.compile(r"\{(\w+):([^{}]+)\}")
MARK = "__ccp_{}__"


def _query(sql: str, dialect: str = "postgres") -> tuple[str, list[str]] | None:
    """(the row query with `{name:type}` placeholders for the parameters it keeps, the parameters it reads from the row)."""
    import sqlglot
    from sqlglot import exp
    types: dict[str, str] = {}

    def mark(m: re.Match) -> str:
        types[m.group(1)] = m.group(2)
        return "'" + MARK.format(m.group(1)) + "'"
    try:
        tree = sqlglot.parse_one(re.sub(r"(?m)^\s*--.*$", "", PLACEHOLDER.sub(mark, sql)), read=dialect)
    except Exception:       # noqa: BLE001 -- not understood: the values stay as drawn
        return None
    # ORM counts often wrap the filtered SELECT in a derived table. Draw a
    # witness from that SELECT and let the caller check the full statement.
    if dialect == "sqlite" and isinstance(tree, exp.Select) and not tree.args.get("where") and not tree.args.get("joins"):
        source = tree.args.get("from_") or tree.args.get("from")
        if source and isinstance(source.this, exp.Subquery):
            tree = source.this.this
    if not isinstance(tree, exp.Select) or tree.args.get("where") is None:
        return None

    def conj(n):
        n = n.this if isinstance(n, exp.Paren) else n
        return conj(n.left) + conj(n.right) if isinstance(n, exp.And) else [n]
    picked, rest = {}, []
    for c in conj(tree.args["where"].this):
        if isinstance(c, exp.In) and len(c.expressions) == 1 and isinstance(c.this, exp.Column):
            c = exp.EQ(this=c.this, expression=c.expressions[0])        # `col IN ($1)`: one value, as `col = $1`
        if isinstance(c, exp.EQ):
            for col, lit in ((c.this, c.expression), (c.expression, c.this)):
                m = re.fullmatch(MARK.format(r"(\w+)"), lit.name) if isinstance(lit, exp.Literal) and lit.is_string else None
                if isinstance(col, exp.Column) and m and m.group(1) not in picked:
                    picked[m.group(1)] = col
                    break
            else:
                rest.append(c)
                continue
            continue
        rest.append(c)
    if not picked:
        return None
    q = tree.copy()
    for k in ("order", "limit", "offset", "group", "having", "distinct", "locks"):
        q.set(k, None)
    q.set("expressions", [exp.cast(col.copy(), "text").as_(f"v_{name}") for name, col in picked.items()])
    if dialect == "sqlite":
        rest.extend(col.copy().is_(exp.Null()).not_() for col in picked.values())
    q.set("where", exp.Where(this=exp.and_(*[c.copy() for c in rest])) if rest else None)
    text = q.limit(1).sql(dialect=dialect)
    text = re.sub("'" + MARK.format(r"(\w+)") + "'", lambda m: "{" + f"{m.group(1)}:{types.get(m.group(1), 'text')}" + "}", text)
    return text, list(picked)


def matched(sb, sql: str, params: dict) -> dict | None:
    """The parameters with each equality value taken from one row the statement can return, or None."""
    dialect = getattr(sb, "engine", "postgres")
    if dialect not in ("postgres", "sqlite") or not params:
        return None
    got = _query(sql, dialect)
    if not got:
        return None
    text, names = got
    try:
        rows = sb.rows(text, {k: v for k, v in params.items() if k not in names})
    except Exception:       # noqa: BLE001 -- the sandbox refused it: the values stay as drawn
        return None
    if not rows:
        return None
    out = dict(params)
    for name in names:
        v = rows[0].get(f"v_{name}")
        if v is None:
            return None
        old = params.get(name)
        out[name] = int(v) if isinstance(old, int) and re.fullmatch(r"-?\d+", str(v)) else v
    return out
