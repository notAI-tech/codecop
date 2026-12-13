"""Parameter values taken from the rows the sandbox holds, so a statement run at a size reads rows it would read in
production instead of nothing.

The statement's parameters come from typedparams/baseline as made-up values (`tenant_id_1`, a list `['p7_1']`). A
column the statement compares with one value is pinned on every generated row (sizes._profile_for), but a value
compared with an expression (`ifNull(json.session_id::Nullable(String), '') IN {p:Array(String)}`), or a list of ids
the app read earlier, matches no generated row: the statement returned nothing and its times said nothing.

Here, after the rows are loaded, every parameter the statement compares with `=`, `IN` (a list parameter or a list of
parameters) or `= ANY(...)` is given values drawn from the rows: `SELECT DISTINCT <the compared expression>` over the
table the comparison reads (the FROM of its own SELECT, the table that grows first). A list gets `list_len` values (a
page of ids), or fewer when the rows hold fewer; the same expression gets the same values wherever it appears (a list
used in a subquery and again outside it). Time parameters and ranges are left alone (their window is made to cover
the rows). A comparison CodeCop cannot read or whose query the server refuses keeps its value and is named.
"""

from __future__ import annotations

import re

PH = re.compile(r"\{(\w+)\s*:\s*([^{}]+)\}")
MARK = "__ccp_"
TIME_TYPE = re.compile(r"(?i)\b(date|datetime\w*|timestamp\w*|time|interval)\b")
NUM_TYPE = re.compile(r"(?i)\b(u?int\d*|float\d*|decimal\w*|numeric|real|double|bigint|smallint|integer|serial\w*)\b")
LIST_LEN = 50        # values in a list parameter: a page of ids (keys read earlier, a page of sessions)


def _dialect(engine: str) -> str:
    return "clickhouse" if engine == "clickhouse" else "postgres"


def _is_list(typ: str) -> bool:
    return typ.strip().lower().startswith("array(") or typ.strip().endswith("[]")


def comparisons(sql: str, engine: str) -> list[dict]:
    """[{params: [names], expr: SQL text of what they are compared with, tables: [names to read it from], list: bool}]
    for every `=`, `IN` and `= ANY` between an expression over columns and parameters."""
    import sqlglot
    from sqlglot import exp
    types = {m.group(1): m.group(2).strip() for m in PH.finditer(sql)}
    marked = PH.sub(lambda m: MARK + m.group(1), sql)
    try:
        tree = sqlglot.parse_one(marked, read=_dialect(engine))
    except Exception:       # noqa: BLE001 -- unreadable: nothing is rebound, the check after the run says what came back
        return []
    aliases = {a.alias.lower(): a.this for a in tree.find_all(exp.Alias) if a.alias and not isinstance(a.this, exp.Column)}

    def marks(node) -> list[str]:
        if node is None:
            return []
        nodes = [node] if isinstance(node, exp.Column) else list(node.find_all(exp.Column))
        return [c.name[len(MARK):] for c in nodes if c.name.startswith(MARK) and c.name[len(MARK):] in types]

    out = []
    seen = set()
    for n in tree.find_all(exp.In, exp.EQ):
        if isinstance(n, exp.In):
            lhs, rhs = n.this, [n.args.get("field")] + list(n.args.get("expressions") or [])
            names = [x for r in rhs for x in marks(r)]
            listed = True
        else:
            lhs, rhs = n.left, n.right
            if marks(lhs) and not marks(rhs):
                lhs, rhs = rhs, lhs
            names = marks(rhs)
            listed = isinstance(rhs, exp.Any) or bool(rhs.find(exp.Any))
        if not names or marks(lhs) or isinstance(lhs, exp.Tuple) or lhs.find(exp.Column) is None:
            continue
        if any(TIME_TYPE.search(types[x]) and not _is_list(types[x]) for x in names):
            continue
        lhs = lhs.copy()
        sel = n.find_ancestor(exp.Select)
        tables = []
        if sel is not None:
            frm = sel.args.get("from_") or sel.args.get("from")
            for t in list(frm.find_all(exp.Table) if frm else []) + [t for j in sel.args.get("joins") or [] for t in j.find_all(exp.Table)]:
                if t.name and t.name not in tables:
                    tables.append(t.name if not t.db else f"{t.db}.{t.name}")
        quals = {t.alias_or_name.lower() for t in (sel or tree).find_all(exp.Table)} | {t.name.lower() for t in (sel or tree).find_all(exp.Table)}

        def bare(node):
            for c in node.find_all(exp.Column):
                if c.table and c.table.lower() in quals:
                    c.set("table", None)
                    c.set("db", None)
            return node
        # a name the statement gives an expression (`sid` for ifNull(json.session_id ...)): the expression itself
        if isinstance(lhs, exp.Column) and not lhs.table and lhs.name.lower() in aliases:
            lhs = aliases[lhs.name.lower()].copy()
        text = bare(lhs).sql(dialect=_dialect(engine))
        key = (tuple(names), text)
        if key in seen:
            continue
        seen.add(key)
        # the same SELECT's fixed filters (`record_kind = 'request'`, `state IN ('a', 'b')`): a list is drawn from rows
        # they keep, so its values meet the statement's other conditions
        fixed = []
        where = sel.args.get("where") if sel is not None else None
        for f in (where.find_all(exp.EQ, exp.In) if where is not None else []):
            if f.find_ancestor(exp.Select) is not sel or marks(f) or f.find(exp.Select) is not None or f.find(exp.Column) is None:
                continue
            sides = [f.left, f.right] if isinstance(f, exp.EQ) else [f.this] + list(f.args.get("expressions") or [])
            if all(isinstance(x, exp.Literal) or x.find(exp.Column) is not None for x in sides) and \
                    any(isinstance(x, exp.Literal) for x in sides):
                fixed.append(bare(f.copy()).sql(dialect=_dialect(engine)))
        out.append({"params": names, "expr": text, "tables": tables, "list": listed or len(names) > 1 or _is_list(types[names[0]]),
                    "types": {x: types[x] for x in names}, "fixed": fixed, "scope": id(sel)})
    return out


def _lit(v, engine: str) -> str:
    """A value as a SQL literal in a WHERE CodeCop writes (ClickHouse reads a backslash as an escape, PostgreSQL not)."""
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, (int, float)):
        return str(v)
    t = str(v).replace("\\", "\\\\") if engine == "clickhouse" else str(v)
    return "'" + t.replace("'", "''") + "'"


def _render(values: list, typ: str, engine: str):
    """A parameter's value as the sandbox binds it: a ClickHouse array literal, a PostgreSQL array text, or one value."""
    def text(v) -> str:
        return v if isinstance(v, str) else str(v)
    if not _is_list(typ):
        return values[0] if isinstance(values[0], (int, float)) else text(values[0])
    if engine == "clickhouse":
        num = bool(NUM_TYPE.search(typ))
        return "[" + ", ".join(str(v) if num and isinstance(v, (int, float)) else "'" + text(v).replace("\\", "\\\\").replace("'", "\\'") + "'"
                               for v in values) + "]"
    from ..baseline import _pg_array_item
    return "{" + ",".join(_pg_array_item(text(v)) for v in values) + "}"


def _draw(sb, expr: str, table: str, n: int, engine: str, where: list[str] | None = None) -> list:
    cond = " AND ".join([f"({expr}) IS NOT NULL"] + [f"({w})" for w in where or []])
    q = f"SELECT DISTINCT {expr} AS v FROM {table} WHERE {cond} LIMIT {n + 1}"
    got = [r.get("v") for r in (sb.rows(q) or [])]
    vals = [v for v in got if v is not None]
    if len(vals) > 1:
        vals = [v for v in vals if v != ""]          # an empty text is a row without the value, not an id the app passes
    return vals[:n]


def bind(sb, sql: str, params: dict, grows: str, engine: str, list_len: int = LIST_LEN) -> tuple[dict, list[dict]]:
    """(params with values drawn from the sandbox's rows, [{params, expr, values, why}] of what was done).

    One value first: kept when a row holds it (a pinned column, a fixture's value), else one a row holds under the
    statement's fixed filters. Then lists, from rows that the same SELECT's fixed filters and one values keep (a page
    of one tenant's sessions), else from any row. The table that grows is tried first, then the comparison's own
    SELECT's other tables."""
    out = dict(params)
    done: list[dict] = []
    cache: dict[tuple, list] = {}
    found = comparisons(sql, engine)
    scalars: dict[int, list[str]] = {}          # scope -> `expr = value` of its one-value comparisons, as bound

    def tables_of(c) -> list[str]:
        return [t for t in c["tables"] if t.split(".")[-1].lower() == grows.lower()] + \
               [t for t in c["tables"] if t.split(".")[-1].lower() != grows.lower()] or [grows]

    def draw(c, n: int, where: list[str]) -> tuple[list, str]:
        why = ""
        for t in tables_of(c):
            for w in ([where, []] if where else [[]]):
                try:
                    vals = _draw(sb, c["expr"], t, n, engine, w)
                except Exception as e:      # noqa: BLE001 -- not this table's expression (or filter): the next one
                    why = " ".join(str(e).split())[:160]
                    continue
                if vals:
                    return vals, ""
                why = f"no row of {t} holds a value of {c['expr']}"
        return [], why

    # one values first: the lists are drawn under them, the list with the most filters first (its values are then used
    # wherever the same expression is listed: an id list in a subquery and again outside it)
    order = [c for c in found if not c["list"]]
    order += sorted((c for c in found if c["list"]), key=lambda c: -(len(c["fixed"]) + sum(1 for x in order if x["scope"] == c["scope"])))
    for c in order:
        p0 = c["params"][0]
        if not c["list"]:
            cur = params.get(p0)
            try:
                held = cur is not None and bool(sb.rows(f"SELECT 1 AS v FROM {tables_of(c)[0]} WHERE ({c['expr']}) = {_lit(cur, engine)} LIMIT 1"))
            except Exception:       # noqa: BLE001 -- not readable here: drawn below
                held = False
            vals, why = ([cur], "") if held else draw(c, 1, c["fixed"])
            if vals:
                out[p0] = vals[0] if held else _render(vals, c["types"][p0], engine)
                scalars.setdefault(c["scope"], []).append(f"{c['expr']} = {_lit(vals[0], engine)}")
            done.append({**c, "values": vals, "why": why})
            continue
        want = list_len if len(c["params"]) == 1 else len(c["params"])
        key = (c["expr"], c["scope"])
        if key not in cache and (c["expr"],) in cache:
            cache[key] = cache[(c["expr"],)]        # the same list wherever the statement uses it (a subquery and outside)
        if key not in cache:
            cache[key], why = draw(c, max(want, list_len), c["fixed"] + scalars.get(c["scope"], []))
            cache.setdefault((c["expr"],), cache[key])
        else:
            why = ""
        vals = cache[key]
        if not vals:
            done.append({**c, "values": [], "why": why or "no value found"})
            continue
        if len(c["params"]) == 1:
            take = vals[:want]
            out[p0] = _render(take, c["types"][p0], engine)
            done.append({**c, "values": take, "why": ""})
        else:       # IN ({p1}, {p2}, ...): one value each
            for i, p in enumerate(c["params"]):
                out[p] = _render([vals[i % len(vals)]], c["types"][p], engine)
            done.append({**c, "values": vals[:len(c["params"])], "why": ""})
    return out, done


FN_START = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:fn|def|func|function)\s|^\s*(?:export\s+)?(?:async\s+)?function\s|^class\s")
DQ = re.compile(r'"(?:\\.|[^"\\])*"', re.S)
SQ = re.compile(r"(?<![&<\w])'(?:\\.|[^'\\\n])*'")
PLAIN_ITEM = re.compile(r"^\s*(?:&?\*?[A-Za-z_][\w.]*(?:\.\w+\(\s*\))*|''|\"\"|-?\d[\d_.]*)\s*$")
LITERAL_LIST = re.compile(r"(?<=[(,=])\s*(?:&\s*|vec!\s*)?\[([^\[\]\n]*)\]")


def code_list_len(root, where: str) -> tuple[int, str] | None:
    """(items, file:line) of the list the code passes, when the code around the query writes it out: a list literal
    bound or passed as an argument (`let ids = [session_id.to_string()]`, `&[session.to_string()]`, `ids = [user.id]`)
    in the query's function (from a few lines above its line to the next definition), all of one length; else None."""
    from pathlib import Path
    rel, _, line = str(where or "").rpartition(":")
    try:
        at = int(line)
        lines = (Path(root) / rel).read_text(errors="replace").splitlines()
    except (ValueError, OSError):
        return None
    lo = next((i for i in range(min(at, len(lines)) - 1, max(0, at - 40) - 1, -1) if FN_START.match(lines[i])), max(0, at - 16))
    hi = at
    while hi < min(len(lines), at + 80) and not (hi > at and FN_START.match(lines[hi])):
        hi += 1
    text = SQ.sub("''", DQ.sub('""', "\n".join(lines[lo:hi])))
    found = {}
    for m in LITERAL_LIST.finditer(text):
        items = [x for x in re.split(r",(?![^()]*\))", m.group(1)) if x.strip()]
        # values, not wrapped binds: `[session_id.to_string()]`, `[user.id]`, `['a', 'b']`; never `[ss(ids)]` (the list
        # itself handed to a bind) or `[Value::U64(limit), ...]` (one bind per placeholder)
        if items and all(PLAIN_ITEM.match(x) for x in items):
            found.setdefault(len(items), f"{rel}:{lo + 1 + text[:m.start()].count(chr(10))}")
    return (next(iter(found)), next(iter(found.values()))) if len(found) == 1 else None


def missing_words(done: list[dict]) -> str:
    """The comparisons no value was found for, in plain words, or ''."""
    miss = [d for d in done if not d.get("values")]
    if not miss:
        return ""
    return "; ".join(f"no generated row holds a value of {_short(d['expr'])} for {', '.join(d['params'])}" for d in miss[:3])


def _short(expr: str) -> str:
    return expr if len(expr) <= 80 else expr[:77] + "..."
