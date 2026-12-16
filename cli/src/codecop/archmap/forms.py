"""Records from statements, parsed from the sqlglot tree (no model).

A projection that works something out is a value: an aggregate gives a number record (measure, from, join, where,
per, having, limit), a `CASE` a decision table, arithmetic a formula. `JSON_BUILD_OBJECT('key', value, ...)` gives one
value per key, named by the key. A scalar subquery is the record of its own query; a CTE or derived table read in FROM
is kept as nested clauses. A view or SQL function a statement reads is replaced by its own query; a materialized view
carries `as_of`: what refreshes it, how often, under what condition.

Clauses are normalised (`table.column`, aliases replaced by their table, parameters as `:name`); `key` is the hash of
that text. Every clause cites one line, found by its names and literals inside the statement's lines.
"""

from __future__ import annotations

import hashlib
import re

from sqlglot import exp

from ..sqlinfo import parse_tree, restore
from .base import Source, add_refresh, app_sites, origin_entry, resolve_targets, store_id
from .model import Map, at, norm_name

JSON_BUILDERS = {"json_build_object", "jsonb_build_object"}
TIME_WORDS = re.compile(r"(?:^|_)(?:at|date|time|day|month|year|created|updated|since|until|from|to)(?:$|_)|At$|Date$|Time$", re.I)
VIEW_RX = re.compile(r"\bCREATE\s+(?:OR\s+REPLACE\s+)?(MATERIALIZED\s+)?VIEW\s+(?:IF\s+NOT\s+EXISTS\s+)?([\w.\"]+)\s+AS\b", re.I)
REFRESH_RX = re.compile(r"\bREFRESH\s+MATERIALIZED\s+VIEW\b", re.I)
WHERE_RX = re.compile(r"\b(?:where|filter|filter_by)\b", re.I)


def _hole_text(text: str, holes: list[str]) -> str:
    text = restore(text, holes)

    def param(m):
        inner = m.group(1).strip()
        return ":" + inner if re.fullmatch(r"[A-Za-z_$][\w$.]*", inner) else ":" + re.sub(r"\W+", "_", inner).strip("_")[:24]
    return re.sub(r"«([^»]*)»", param, text)


def _sql(node, holes: list[str]) -> str:
    try:
        node = node.copy()
        for ident in node.find_all(exp.Identifier):       # names as developers write them, without quotes
            if re.fullmatch(r"[A-Za-z_]\w*", ident.name or ""):
                ident.set("quoted", False)
        text = node.sql(dialect="postgres", comments=False)
    except Exception:       # noqa: BLE001 - a node the generator cannot write
        try:                # e.g. ClickHouse `FINAL`: only its own dialect writes it
            text = node.sql(dialect="clickhouse", comments=False)
        except Exception:   # noqa: BLE001
            text = type(node).__name__
    return re.sub(r"\s+", " ", _hole_text(text, holes)).strip()


def _key(*parts: str) -> str:
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:8]


def _is_agg(node) -> bool:
    if isinstance(node, exp.AggFunc):
        return True
    return isinstance(node, exp.Anonymous) and str(node.name).lower().endswith("_agg")


def _has(node, test) -> bool:
    """`test` holds for a node of this expression, not counting the inside of subqueries."""
    stack = [node]
    while stack:
        n = stack.pop()
        if test(n):
            return True
        if isinstance(n, exp.Subquery) and n is not node:
            continue
        stack.extend(c for c in n.iter_expressions())
    return False


def _arith(n) -> bool:
    return isinstance(n, (exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Mod)) and bool(list(n.find_all(exp.Column)))


class Ctx:
    """Where a statement's text is, to cite lines: (file, first line, last line) and the repository's text."""

    def __init__(self, src: Source, file: str, lo: int, hi: int, holes: list[str]):
        self.src, self.file, self.lo, self.hi, self.holes = src, file, lo, max(hi, lo), holes
        self._aliases: dict[int, tuple[exp.Select, dict[str, str]]] = {}

    def qualify(self, node, sel: exp.Select):
        """Columns named `table.column`: an alias replaced by its table, an unqualified column given the only table."""
        # Each statement owns its SELECTs. Reuse their aliases across projections and filter
        # terms without retaining syntax trees beyond this statement or mixing nested scopes.
        key = id(sel)
        if key not in self._aliases:
            self._aliases[key] = (sel, _sources(sel))
        _, srcs = self._aliases[key]
        tables = set(srcs.values())
        c = node.copy()
        for col in c.find_all(exp.Column):
            if col.table and col.table.lower() in srcs:
                col.set("table", exp.to_identifier(srcs[col.table.lower()]))
            elif not col.table and len(tables) == 1 and not col.name.startswith("__qp"):
                col.set("table", exp.to_identifier(next(iter(tables))))
        return c

    def cite(self, node_or_tokens, lo: int | None = None, hi: int | None = None) -> str:
        if isinstance(node_or_tokens, list):
            tokens = node_or_tokens
        else:
            cols = list(node_or_tokens.find_all(exp.Column))
            tokens = [c.name for c in cols] + \
                     [str(l.this) for l in node_or_tokens.find_all(exp.Literal) if l.is_string and len(str(l.this)) > 1]
            # `Project.id` beats a line that only says `id`; a run-time part (`:self.id`) by the names in it
            tokens += [f"{c.table}.{c.name}" for c in cols if c.table and not c.name.startswith("__qp")]
            for c in cols:
                hm = re.fullmatch(r"__qp(\d+)__", c.name)
                if hm and int(hm.group(1)) < len(self.holes):
                    tokens += re.findall(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*", self.holes[int(hm.group(1))])
            if isinstance(node_or_tokens, exp.Func) or _has(node_or_tokens, _is_agg):
                tokens += [type(a).__name__.upper() if not isinstance(a, exp.Anonymous) else str(a.name)
                           for a in node_or_tokens.find_all(exp.AggFunc, exp.Anonymous)]
        tokens = [t for t in dict.fromkeys(tokens) if t and "__qp" not in t]
        a, b = lo or self.lo, hi or self.hi
        best, score = a, 0
        for n in range(a, b + 1):
            text = self.src.line(self.file, n).lower()
            got = sum(1 for t in tokens if re.search(rf"(?<![\w$]){re.escape(t.lower())}(?![\w$])", text))
            if got > score:
                best, score = n, got
        return at(self.file, best)


def _sources(sel: exp.Select) -> dict[str, str]:
    """alias -> table of a SELECT's FROM and JOINs."""
    out = {}
    for t in sel.find_all(exp.Table):
        if t.find_ancestor(exp.Select) is sel and t.name:
            out[(t.alias or t.name).lower()] = t.name
    return out


class Builder:
    def __init__(self, m: Map, src: Source, views: dict[str, dict], functions: dict[str, dict]):
        self.m, self.src, self.views, self.functions = m, src, views, functions

    # -- one SELECT's clauses ---------------------------------------------------------------------------------------
    def clauses(self, sel: exp.Select, ctx: Ctx, ctes: dict, lo: int | None = None, hi: int | None = None) -> list[dict]:
        out: list[dict] = []
        h = ctx.holes
        frm = sel.args.get("from") or sel.args.get("from_")
        joins = sel.args.get("joins") or []
        for i, src in enumerate(([frm.this] if frm is not None else []) + [j.this for j in joins]):
            j = joins[i - 1] if i > 0 else None
            c: dict = {"c": "join" if j is not None else "from"}
            if j is not None:
                c["kind"] = (j.side or j.kind or "inner").lower()
                if j.args.get("on") is not None:
                    c["on"] = _sql(ctx.qualify(j.args["on"], sel), h)
            if isinstance(src, exp.Table) and src.name.lower() in ctes and not src.db:
                cte = ctes[src.name.lower()]
                c.update(cte=src.name, clauses=self.select_clauses(cte, ctx, ctes))      # a CTE is cited where it is written
            elif isinstance(src, exp.Table):
                c["store"] = store_id(self.m, src.name)
                view = self.views.get(norm_name(src.name).lower())
                if view:
                    c["view"] = view["values"]
            elif isinstance(src, exp.Subquery) and isinstance(src.this, exp.Select):
                c.update({"as": src.alias or "", "clauses": self.select_clauses(src.this, ctx, ctes, lo, hi)})
            else:
                continue
            c["at"] = ctx.cite([src.alias_or_name] if hasattr(src, "alias_or_name") else [], lo, hi)
            out.append(c)
        where = sel.args.get("where")
        if where is not None:
            from ..sqlinfo import conjuncts
            # cited from the line where the statement's filter starts (`where:`, `.filter(`, WHERE): a column also
            # listed among the selected fields is not cited at the select
            a, b = lo or ctx.lo, hi or ctx.hi
            wlo = next((n for n in range(a, b + 1) if WHERE_RX.search(ctx.src.line(ctx.file, n))), None)
            for term in conjuncts(where):
                t = ctx.qualify(term, sel)
                cols = [col.name for col in t.find_all(exp.Column) if not col.name.startswith("__qp")]
                c = {"c": "where", "expr": _sql(t, h), "at": ctx.cite(term, wlo or lo, hi)}
                if any(TIME_WORDS.search(n) for n in cols) and isinstance(term, (exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Between)):
                    c["time"] = True
                out.append(c)
        group = sel.args.get("group")
        if group is not None:
            for g in group.expressions:
                out.append({"c": "per", "expr": _sql(ctx.qualify(g, sel), h), "at": ctx.cite(g, lo, hi)})
        having = sel.args.get("having")
        if having is not None:
            out.append({"c": "having", "expr": _sql(ctx.qualify(having.this, sel), h), "at": ctx.cite(having.this, lo, hi)})
        limit = sel.args.get("limit")
        offset = sel.args.get("offset")
        order = sel.args.get("order")
        if order is not None and (limit is not None or offset is not None):        # which rows a cap keeps
            out.append({"c": "order", "expr": ", ".join(_sql(ctx.qualify(o, sel), h) for o in order.expressions),
                        "at": ctx.cite([c.name for c in order.find_all(exp.Column)], lo, hi)})
        if limit is not None and limit.expression is not None:
            out.append({"c": "limit", "expr": _sql(limit.expression, h),
                        "at": ctx.cite(limit.expression if list(limit.expression.find_all(exp.Column)) else ["limit"], lo, hi)})
        if offset is not None and offset.expression is not None:
            out.append({"c": "offset", "expr": _sql(offset.expression, h), "at": ctx.cite(offset.expression, lo, hi)})
        for fn in sel.find_all(exp.Anonymous):
            f = self.functions.get(str(fn.name).lower())
            if f and fn.find_ancestor(exp.Select) is sel:
                out.append({"c": "helper", "unit": f["unit"], "record": f.get("value", ""), "at": ctx.cite([str(fn.name)], lo, hi)})
        for c in out:
            c["found"] = "parsed"
            c["key"] = _key(c["c"], c.get("expr", ""), c.get("store", ""), c.get("on", ""), c.get("cte", ""))
        return out

    def select_clauses(self, sel, ctx: Ctx, ctes: dict, lo=None, hi=None) -> list[dict]:
        """A nested query (CTE, derived table): its measures and its clauses."""
        if not isinstance(sel, exp.Select):
            return []
        out = []
        for p in sel.expressions:
            e = p.unalias() if isinstance(p, exp.Alias) else p
            if _has(e, _is_agg) or _has(e, _arith):
                out.append({"c": "measure", "expr": _sql(ctx.qualify(e, sel), ctx.holes), "as": p.alias_or_name,
                            "at": ctx.cite(e, lo, hi), "found": "parsed"})
        return out + self.clauses(sel, ctx, ctes, lo, hi)

    # -- values of a statement ----------------------------------------------------------------------------------------
    def values(self, tree, ctx: Ctx, owner: str) -> list[dict]:
        """[{name, record}] for every projection of the statement's top SELECT that works something out."""
        sel = tree.expression if isinstance(tree, exp.Create) else tree
        if isinstance(sel, exp.Subquery):
            sel = sel.this
        if not isinstance(sel, exp.Select):
            return []
        ctes = {c.alias_or_name.lower(): c.this for c in sel.find_all(exp.CTE)}
        found: list[tuple[str, object, exp.Select, int]] = []
        cursor = [ctx.lo]

        def walk(name: str, e, s: exp.Select):
            e = e.unalias() if isinstance(e, exp.Alias) else e
            if isinstance(e, exp.Anonymous) and str(e.name).lower() in JSON_BUILDERS:
                args = e.expressions
                for k, v in zip(args[0::2], args[1::2]):
                    key = str(k.this) if isinstance(k, exp.Literal) else _sql(k, ctx.holes)
                    line = self._find_line(ctx, f"'{key}'", cursor[0])
                    cursor[0] = line
                    walk(f"{name}.{key}" if name else key, v, s)
                return
            inner = e
            while isinstance(inner, (exp.Coalesce, exp.Cast, exp.Paren)) and isinstance(inner.this, (exp.Subquery, exp.Paren, exp.Coalesce, exp.Cast)):
                inner = inner.this
            if isinstance(inner, exp.Subquery) and isinstance(inner.this, exp.Select) and inner.this.expressions:
                sub = inner.this
                found.append((name, sub.expressions[0], sub, cursor[0]))
                return
            if isinstance(e, exp.Column) and e.table:
                # a column of a derived table or CTE (`LEFT JOIN (SELECT k, COUNT(*) AS n ...) AS a` ... `a.n`)
                inner_sel = derived(s).get(e.table.lower())
                for p in getattr(inner_sel, "expressions", []):
                    if p.alias_or_name == e.name:
                        pe = p.unalias() if isinstance(p, exp.Alias) else p
                        if _has(pe, _is_agg) or _has(pe, _arith):
                            found.append((name, pe, inner_sel, cursor[0]))
                return
            if _has(e, _is_agg) or _has(e, lambda n: isinstance(n, exp.Case)) or _has(e, _arith):
                found.append((name, e, s, cursor[0]))

        def derived(s: exp.Select) -> dict:
            out = {}
            frm = s.args.get("from") or s.args.get("from_")
            for src in ([frm.this] if frm is not None else []) + [j.this for j in s.args.get("joins") or []]:
                if isinstance(src, exp.Subquery) and isinstance(src.this, exp.Select) and src.alias:
                    out[src.alias.lower()] = src.this
                elif isinstance(src, exp.Table) and src.name.lower() in ctes and isinstance(ctes[src.name.lower()], exp.Select):
                    out[(src.alias or src.name).lower()] = ctes[src.name.lower()]
            return out

        for p in sel.expressions:
            walk(p.alias if isinstance(p, exp.Alias) else (p.name if isinstance(p, exp.Column) else ""), p, sel)
        out = []
        for i, (name, e, s, line) in enumerate(found):
            hi = (found[i + 1][3] - 1) if i + 1 < len(found) and found[i + 1][3] > line else ctx.hi
            lo = line if line > ctx.lo else ctx.lo
            name = name or _sql(e, ctx.holes)[:40]
            out.append({"name": name, "record": self.record(e, s, ctx, ctes, lo, hi)})
        return out

    def _find_line(self, ctx: Ctx, needle: str, start: int) -> int:
        for n in range(start, ctx.hi + 1):
            if needle in ctx.src.line(ctx.file, n):
                return n
        return start

    def record(self, e, sel: exp.Select, ctx: Ctx, ctes: dict, lo: int, hi: int) -> dict:
        h = ctx.holes
        e = e.unalias() if isinstance(e, exp.Alias) else e
        q = ctx.qualify(e, sel)
        top = q
        while isinstance(top, (exp.Coalesce, exp.Cast, exp.Paren)) and not isinstance(top.this, exp.Column):
            top = top.this
        if isinstance(top, exp.Case) and not _has(top, _is_agg):
            rows = [{"when": [_sql(i.this, h)], "then": _sql(i.args.get("true"), h), "at": ctx.cite(i, lo, hi), "found": "parsed"}
                    for i in top.args.get("ifs") or []]
            rec = {"form": "decision", "rung": 1, "wins": "first", "rows": rows}
            if top.args.get("default") is not None:
                rec["default"] = {"then": _sql(top.args["default"], h), "at": ctx.cite(top.args["default"], lo, hi)}
            rec["clauses"] = self.clauses(sel, ctx, ctes, lo, hi)
            return rec
        if not _has(q, _is_agg) and _has(q, _arith):
            inputs = [{"name": c.name, "from": f"{c.table}.{c.name}" if c.table else c.name, "at": ctx.cite([c.name], lo, hi)}
                      for c in {c.name: c for c in q.find_all(exp.Column) if not c.name.startswith("__qp")}.values()]
            return {"form": "money", "rung": 1, "formula": _sql(q, h), "at": ctx.cite(e, lo, hi), "found": "parsed",
                    "inputs": inputs, "clauses": self.clauses(sel, ctx, ctes, lo, hi)}
        measure = {"c": "measure", "expr": _sql(q, h), "at": ctx.cite(e, lo, hi), "found": "parsed"}
        aggs = [str(a.name).lower() if isinstance(a, exp.Anonymous) else type(a).__name__.lower()
                for a in q.find_all(exp.AggFunc, exp.Anonymous) if _is_agg(a)]
        if aggs:
            measure["agg"] = aggs[0] if len(aggs) == 1 else aggs
        if isinstance(top, exp.Window):
            measure["over"] = _sql(top.args.get("partition_by")[0], h) if top.args.get("partition_by") else "all rows"
        measure["key"] = _key("measure", measure["expr"])
        return {"form": "number", "rung": 1, "clauses": [measure] + self.clauses(sel, ctx, ctes, lo, hi)}


def _statement_place(site: dict) -> tuple[str, int, int]:
    """Where the statement's text is written: its `.sql` file for a named query, else the call site."""
    nq = site.get("named_query")
    sql = site.get("sql") or ""
    if nq and nq.get("file"):
        return nq["file"], int(nq["line"]), int(nq["line"]) + sql.count("\n") + 1
    return site["file"], int(site["line"]), int(site.get("end_line") or site["line"]) + (sql.count("\n") if site.get("kind") == "sql_file" else 0)


def _name_at(src: Source, file: str, lo: int, hi: int, name: str) -> str:
    leaf = name.split(".")[-1]
    for n in range(lo, hi + 1):
        if re.search(rf"(?<![\w$]){re.escape(leaf)}(?![\w$])", src.line(file, n)):
            return at(file, n)
    return ""


def _add_value(m: Map, owner_file: str, owner: str, name: str, rec: dict, src: Source, place: tuple[str, int, int]) -> str:
    vid = m.id("value", f"{owner_file}#{owner}.{name}")
    rec["of"] = vid
    name_at = _name_at(src, place[0], place[1], place[2], name)
    if not name_at:          # the code's own word for it: the function that works it out
        name, name_at = owner, _name_at(src, owner_file, max(1, place[1] - 60), place[1], owner) or at(*place[:2])
    first = next((c["at"] for c in rec.get("clauses") or [] if c["c"] == "measure"), "") or rec.get("at", "")
    m.add({"id": vid, "type": "value", "kind": rec["form"], "name": name, "name_at": name_at, "rung": rec["rung"],
           "at": first or at(*place[:2]), "found": "parsed"})
    m.records.append(rec)
    for c in rec.get("clauses") or []:
        if c.get("store") and c["c"] in ("from", "join"):
            m.link({"type": "computed_from", "from": vid, "to": c["store"], "clause": c["key"], "at": c["at"], "found": "parsed"})
    return vid


def view_definitions(inv: dict) -> dict[str, dict]:
    """name -> the statement that defines the view now: a schema file before a migration, then the last migration."""
    best: dict[str, tuple] = {}
    for s in inv.get("call_sites") or []:
        if s.get("is_test"):
            continue
        mm = VIEW_RX.search(s.get("sql") or "")
        if not mm:
            continue
        name = norm_name(mm.group(2)).lower()
        rank = (0 if "migrat" in s["file"].lower() else 1, s["file"], s["line"])
        if name not in best or rank > best[name][0]:
            best[name] = (rank, s, bool(mm.group(1)))
    return {n: {"site": s, "materialized": mat} for n, (_, s, mat) in best.items()}


def add_views(m: Map, inv: dict, src: Source, b: Builder) -> None:
    read = {norm_name(t).lower() for s in app_sites(inv) for t in s.get("tables") or []}
    for name, d in view_definitions(inv).items():
        s = d["site"]
        if "migrat" in s["file"].lower() and name not in read:
            continue            # a view a migration made on its way to another: nothing reads it
        tree, holes = parse_tree(s["sql"], s.get("engine") or "postgres")
        sid = store_id(m, name)
        place = _statement_place(s)
        store = m.add({"id": sid, "type": "store", "kind": "materialized view" if d["materialized"] else "view",
                       "name": name, "columns": [], "at": at(s["file"], s["line"]), "filled_by": [], "found": "parsed"})
        store["kind"] = "materialized view" if d["materialized"] else "view"
        store["at"] = at(s["file"], s["line"])
        store.pop("unknown", None)
        b.views[name] = {"store": sid, "values": []}
        if tree is None or not isinstance(tree, exp.Create):
            m.not_read.append({"what": "view query not parsed", "at": store["at"]})
            continue
        body = tree.expression
        store["columns"] = [p.alias_or_name for p in getattr(body, "expressions", [])]
        store["from"] = sorted({store_id(m, t.name) for t in body.find_all(exp.Table)
                                if t.name.lower() not in {c.alias_or_name.lower() for c in body.find_all(exp.CTE)}})
        ctx = Ctx(src, place[0], place[1], place[2], holes)
        for v in b.values(tree, ctx, name):
            vid = _add_value(m, s["file"], name, v["name"], v["record"], src, place)
            b.views[name]["values"].append(vid)
        store["query"] = b.views[name]["values"]


def add_functions(m: Map, inv: dict, src: Source, b: Builder) -> None:
    for f in inv.get("sql_functions") or []:
        file, line = f["defined_at"].rsplit(":", 1)
        uid = m.id("unit", f"{file}#{f['name']}")
        m.add({"id": uid, "type": "unit", "kind": "sql function", "name": f["name"], "at": f["defined_at"], "found": "parsed"})
        b.functions[f["name"]] = {"unit": uid}
        mm = re.search(r"\$(\w*)\$(.*)\$\1\$", f["sql"], re.S)
        body = (mm.group(2) if mm else "").strip().rstrip(";")
        tree, holes = parse_tree(body, "postgres") if body else (None, [])
        if tree is None:
            continue
        n = int(line)
        ctx = Ctx(src, file, n, n + f["sql"].count("\n"), holes)
        for v in b.values(tree, ctx, f["name"]):
            b.functions[f["name"]]["value"] = _add_value(m, file, f["name"], v["name"], v["record"], src, (file, n, ctx.hi))


def add_statement_records(m: Map, inv: dict, src: Source, b: Builder) -> None:
    for s in app_sites(inv):
        if not s.get("sql") or s.get("statement") in ("ddl", "unknown") or not s.get("parse_ok", True):
            continue
        tree, holes = parse_tree(s["sql"], s.get("engine") or "")
        if tree is None:
            continue
        place = _statement_place(s)
        ctx = Ctx(src, place[0], place[1], place[2], holes)
        owner = re.split(r"[.)]", s.get("symbol") or "")[-1].strip() or "statement"
        vids = [_add_value(m, s["file"], owner, v["name"], v["record"], src, place) for v in b.values(tree, ctx, owner)]
        # a view read as it is: its values are this statement's values, worked out by the view's query
        for t in s.get("tables") or []:
            view = b.views.get(norm_name(t).lower())
            if view and not vids:
                vids.extend(view["values"])
        if not vids:
            continue
        for o in s.get("origins") or []:
            eid = origin_entry(m, src, inv, o)
            if eid in m.things:
                logic = m.things[eid]["logic"]
                logic.extend(v for v in vids if v not in logic)


def add_refreshes(m: Map, inv: dict, src: Source, b: Builder, depth: int) -> None:
    """What refreshes each materialized view, then `as_of` on the records its query gives."""
    mats = [n for n, v in b.views.items() if m.things[v["store"]]["kind"] == "materialized view"]
    if not mats:
        return
    for s in inv.get("call_sites") or []:
        if s.get("is_test") or not REFRESH_RX.search(s.get("sql") or ""):
            continue
        named = [norm_name(t).lower() for t in s.get("tables") or [] if norm_name(t).lower() in mats]
        if named:
            fn, start = src.enclosing(s["file"], s["line"])
            points = [{"stores": named, "file": s["file"], "line": s["line"], "fn": fn, "start": start, "guards": []}]
        else:
            points = resolve_targets(m, src, s, mats, depth)
        for p in points:
            for name in p["stores"]:
                add_refresh(m, inv, src, b.views[name]["store"], p, "refresh", depth)
    for name in mats:
        store = m.things[b.views[name]["store"]]
        if not store["filled_by"]:
            store["filled_by"].append({"status": "writer unknown"})
        for r in m.records:
            if r.get("of") in b.views[name]["values"]:
                r["as_of"] = {"store": store["id"], "refreshed": [
                    {k: v for k, v in fb.items() if k in ("by", "how_often", "conditions", "callback", "at", "status")}
                    for fb in store["filled_by"]]}


def build_records(m: Map, inv: dict, src: Source, depth: int) -> None:
    b = Builder(m, src, {}, {})
    add_functions(m, inv, src, b)
    add_views(m, inv, src, b)
    add_statement_records(m, inv, src, b)
    add_refreshes(m, inv, src, b, depth)
    from . import filters, templates
    filters.add(m, inv, src)
    templates.add(m, inv, src)
