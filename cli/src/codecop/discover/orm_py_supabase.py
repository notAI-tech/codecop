"""supabase-py (postgrest-py) query-builder chains as SQL sites: the same PostgREST request as supabase-js, so the same
translation (discover/postgrest.py).

    client.table("notes").select("id, title", count="exact").eq("user_id", uid).order("created_at", desc=True)
          .range(0, 19).execute()

A chain starts at `<client>.table("t")` / `<client>.from_("t")` (optionally after `.schema("s")`) or `<client>.rpc("fn",
{...})` in a module that imports `supabase` / `postgrest` (storage `.storage.from_(...)` is left alone). Steps: select
(columns, count=, head=), insert / upsert (json, on_conflict=, ignore_duplicates=, returning=, count=), update, delete,
eq, neq, gt, gte, lt, lte, like, ilike, is_, in_, contains, contained_by, overlaps, text_search, match, filter, or_,
not_.<op>, like_any_of / like_all_of / ilike_any_of / ilike_all_of, order (desc=, nullsfirst=, foreign_table=), limit
(foreign_table=), range, single, maybe_single. Writes return the written rows unless `returning="minimal"`
(postgrest-py's default is representation). A chain kept in a name and finished later (`q = q.eq(...)`) is translated
as far as the first chain goes (the later steps are not followed in Python).
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from . import postgrest as P
from .orm_py import Emitter, Mod, Project, Stats, src, str_const

NAME = "supabase_py"
USES = re.compile(r"^\s*(?:from|import)\s+(?:supabase|postgrest|supabase_py_async|acouchbase)\b", re.M)
FILTERS = {"eq", "neq", "gt", "gte", "lt", "lte", "like", "ilike", "is_", "in_", "contains", "contained_by", "overlaps",
           "text_search", "match", "filter", "or_", "like_any_of", "like_all_of", "ilike_any_of", "ilike_all_of",
           "range_gt", "range_gte", "range_lt", "range_lte", "range_adjacent", "fts", "plfts", "phfts", "wfts", "cs", "cd", "ov"}
WRITES = {"insert", "upsert", "update", "delete"}
SHAPE = {"select", "order", "limit", "range", "single", "maybe_single", "offset"}
NO_OP = {"execute", "csv", "explain", "returns"}
PY_OP = {"is_": "is", "in_": "in", "contained_by": "cd", "contains": "cs", "overlaps": "ov", "range_gt": "sr",
         "range_gte": "nxl", "range_lt": "sl", "range_lte": "nxr", "range_adjacent": "adj"}
FTS_TYPE = {"plain": "plfts", "phrase": "phfts", "websearch": "wfts"}


class Skip(Exception):
    pass


def chain(node: ast.AST) -> tuple[ast.AST, list[tuple[str, ast.Call | None]]]:
    """`a.b(x).c.d(y)` as (a, [(b, call), (c, None), (d, call)])."""
    steps = []
    cur = node
    while True:
        if isinstance(cur, ast.Call) and isinstance(cur.func, ast.Attribute):
            steps.append((cur.func.attr, cur))
            cur = cur.func.value
        elif isinstance(cur, ast.Attribute):
            steps.append((cur.attr, None))
            cur = cur.value
        elif isinstance(cur, ast.Await):
            cur = cur.value
        else:
            break
    steps.reverse()
    return cur, steps


def lit(node: ast.AST | None) -> str:
    """A value as SQL: a literal, or a «run-time part»."""
    if isinstance(node, ast.Constant):
        v = node.value
        if v is None:
            return "NULL"
        if isinstance(v, bool):
            return "TRUE" if v else "FALSE"
        if isinstance(v, (int, float)):
            return repr(v)
        if isinstance(v, str):
            return "'" + v.replace("'", "''") + "'"
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub) and isinstance(node.operand, ast.Constant):
        return "-" + repr(node.operand.value)
    return "«" + src(node)[:80].replace("»", ">").replace("«", "<") + "»" if node is not None else "NULL"


def kw(call: ast.Call | None, name: str) -> ast.AST | None:
    if call is None:
        return None
    return next((k.value for k in call.keywords if k.arg == name), None)


def const_str(node) -> str | None:
    s = str_const(node)
    if s is None and isinstance(node, ast.Attribute):       # CountMethod.exact
        return node.attr
    return s


class Finder(ast.NodeVisitor):
    def __init__(self, mod: Mod, schema: P.Schema, emitter: Emitter, stats: Stats):
        self.mod, self.schema, self.out, self.stats = mod, schema, emitter, stats
        self.func: list[str] = []
        self.funcnode: list[ast.AST] = []
        self.loops = 0
        self.inner: set[int] = set()

    def _scope(self, node, name):
        self.func.append(name)
        self.funcnode.append(node)
        loops, self.loops = self.loops, 0
        self.generic_visit(node)
        self.loops = loops
        self.func.pop()
        self.funcnode.pop()

    def visit_FunctionDef(self, node):
        self._scope(node, node.name)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node):
        self._scope(node, node.name)

    def _loop(self, node):
        self.loops += 1
        self.generic_visit(node)
        self.loops -= 1

    visit_For = visit_AsyncFor = visit_While = _loop

    def visit_Call(self, node: ast.Call):
        if id(node) not in self.inner:
            base, steps = chain(node)
            names = [s[0] for s in steps]
            start = next((i for i, (n, c) in enumerate(steps) if n in ("table", "from_", "rpc") and c is not None and c.args), -1)
            if start >= 0 and "storage" not in names[:start] and "storage" not in src(base).lower():
                for _n, c in steps:
                    if c is not None:
                        self.inner.add(id(c))
                follow = names[start + 1:]
                if names[start] == "rpc" or any(n in FILTERS | WRITES | SHAPE | NO_OP for n in follow):
                    self.translate(node, steps, start)
        self.generic_visit(node)

    def translate(self, node: ast.Call, steps, start: int) -> None:
        self.stats.seen += 1
        where = f"{self.mod.rel}:{node.lineno}"
        try:
            req = self.request(steps, start)
            made = P.translate(req, self.schema)
        except (Skip, P.Untranslatable) as e:
            self.stats.miss(str(e)[:120], where)
            return
        except Exception as e:      # noqa: BLE001 -- one odd call must not stop the module
            self.stats.miss(f"internal error ({type(e).__name__})", where)
            return
        self.stats.translated += 1
        for op, sql in made:
            notes = list(req.notes)
            if op == "count":
                notes.append("the count PostgREST adds for count='exact' beside a range (pgrst_source_count)")
            self.out.emit(self.mod, node, ".".join(self.func) or "<module>", sql, sink=f"supabase.{steps[start][0]}",
                          in_loop=self.loops > 0, model=req.table, operation="select" if op == "count" else op,
                          confidence=("low", "medium", "high")[req.level], notes="; ".join(dict.fromkeys(notes)),
                          engine="postgres")

    # -- the request ---------------------------------------------------------------------------------------------
    def request(self, steps, start: int) -> P.Request:
        r = P.Request()
        name, call = steps[start]
        first = const_str(call.args[0]) if call.args else None
        if first is None:
            raise Skip("table or function chosen at run time")
        if start > 0 and steps[start - 1][0] == "schema" and steps[start - 1][1] is not None:
            sch = const_str(steps[start - 1][1].args[0]) if steps[start - 1][1].args else None
            if sch:
                first = f"{sch}.{first}"
        r.table = first
        if name == "rpc":
            r.method = "rpc"
            params = call.args[1] if len(call.args) > 1 else kw(call, "params")
            if isinstance(params, ast.Dict) and all(isinstance(k, ast.Constant) for k in params.keys):
                r.args = [(k.value, lit(v)) for k, v in zip(params.keys, params.values)]
            elif params is not None:
                r.args_runtime = src(params)
            c = const_str(kw(call, "count"))
            if c:
                r.count = c
        rest = list(steps[start + 1:])
        neg = False
        for sname, scall in rest:
            if sname in NO_OP:
                continue
            if sname == "not_":
                neg = True
                continue
            if scall is None:
                continue
            self.apply(r, sname, scall, neg)
            neg = False
        if r.method in WRITES and r.select is None:
            ret = const_str(kw(next((c for n, c in rest if n in WRITES), None), "returning"))
            if ret != "minimal":
                r.select = "*"       # postgrest-py returns the written rows by default
        return r

    def apply(self, r: P.Request, name: str, call: ast.Call, neg: bool) -> None:
        a = call.args
        if name == "select":
            cols = [const_str(x) for x in a]
            if any(c is None for c in cols):
                raise Skip("select list chosen at run time")
            r.select = ",".join(cols) if cols else "*"
            c = const_str(kw(call, "count"))
            if c:
                r.count = c
            h = kw(call, "head")
            r.head = isinstance(h, ast.Constant) and h.value is True
            return
        if name in WRITES:
            r.method = name
            body = a[0] if a else kw(call, "json")
            if name != "delete" and body is not None:
                self.values(r, body)
            c = const_str(kw(call, "count"))
            if c:
                r.count = c
            if name == "upsert":
                oc = const_str(kw(call, "on_conflict"))
                if oc:
                    r.on_conflict = [x.strip() for x in oc.split(",") if x.strip()]
                ig = kw(call, "ignore_duplicates")
                r.ignore_duplicates = isinstance(ig, ast.Constant) and ig.value is True
            return
        if name == "order":
            col = const_str(a[0]) if a else None
            if col is None:
                raise Skip("order column chosen at run time")
            d = kw(call, "desc")
            ft = const_str(kw(call, "foreign_table"))
            nf = kw(call, "nullsfirst")
            path, col = self.path_col(col, ft)
            if d is not None and not isinstance(d, ast.Constant):
                r.lower(1, "order direction chosen at run time")
            r.order.append((path, col, not (isinstance(d, ast.Constant) and d.value is True),
                            (nf.value if isinstance(nf, ast.Constant) else None)))
            return
        if name in ("limit", "offset"):
            ft = const_str(kw(call, "foreign_table"))
            path = tuple(ft.split(".")) if ft else ()
            cur = r.limits.get(path, (None, None))
            v = lit(a[0]) if a else None
            r.limits[path] = (v, cur[1]) if name == "limit" else (cur[0], v)
            return
        if name == "range":
            if len(a) < 2:
                raise Skip("range() without both ends")
            lo, hi = lit(a[0]), lit(a[1])
            r.limits[()] = P.range_limit(lo.strip("«»"), hi.strip("«»"))
            return
        if name in ("single", "maybe_single"):
            r.single = True
            return
        if name == "or_":
            text = const_str(a[0]) if a else None
            if text is None and a and isinstance(a[0], ast.JoinedStr):
                text = "".join(v.value if isinstance(v, ast.Constant) else "«" + src(v.value)[:60] + "»" for v in a[0].values)
            if text is None:
                raise Skip("or_() filter string built at run time")
            ft = const_str(kw(call, "reference_table")) or const_str(kw(call, "foreign_table"))
            r.filters.append((tuple(ft.split(".")) if ft else (), P.parse_logic(text, "OR")))
            return
        if name == "match":
            d = a[0] if a else None
            if not isinstance(d, ast.Dict) or not all(isinstance(k, ast.Constant) for k in d.keys):
                raise Skip("match() dict built at run time")
            for k, v in zip(d.keys, d.values):
                path, col = self.path_col(k.value, None)
                r.filters.append((path, P.make_cond(col, "eq", "", neg=neg, sql_value=lit(v))))
            return
        col = const_str(a[0]) if a else None
        if col is None:
            raise Skip(f"{name}() column chosen at run time")
        path, col = self.path_col(col, None)
        v = a[1] if len(a) > 1 else None
        if name == "filter":
            op = const_str(v)
            val = a[2] if len(a) > 2 else None
            if op is None:
                raise Skip("filter() operator chosen at run time")
            if op.startswith("not."):
                neg, op = not neg, op[4:]
            sv = const_str(val)
            if sv is not None:
                r.filters.append((path, P.make_cond(col, op, sv, neg=neg)))
            else:
                r.filters.append((path, P.make_cond(col, op, "", neg=neg, sql_value=lit(val))))
            return
        if name in ("in_", "like_any_of", "like_all_of", "ilike_any_of", "ilike_all_of", "contains", "contained_by", "overlaps") \
                and isinstance(v, (ast.List, ast.Tuple)) and all(isinstance(e, ast.Constant) for e in v.elts):
            sql_value = "'{" + ",".join(str(e.value).replace("'", "''") for e in v.elts) + "}'"
        elif name in ("like_any_of", "like_all_of", "ilike_any_of", "ilike_all_of") and isinstance(v, ast.Constant):
            sql_value = "'{" + str(v.value).replace("'", "''") + "}'"
        else:
            sql_value = lit(v)
        if name in ("like_any_of", "like_all_of", "ilike_any_of", "ilike_all_of"):
            base = "ilike" if name.startswith("i") else "like"
            r.filters.append((path, P.make_cond(col, f"{base}({'any' if 'any' in name else 'all'})", "", neg=neg, sql_value=sql_value)))
        elif name == "text_search":
            opts = kw(call, "options") or (a[2] if len(a) > 2 else None)
            kind, cfg = "fts", ""
            if isinstance(opts, ast.Dict):
                for k, x in zip(opts.keys, opts.values):
                    if isinstance(k, ast.Constant) and k.value == "type":
                        kind = FTS_TYPE.get(const_str(x) or "", "fts")
                    if isinstance(k, ast.Constant) and k.value == "config":
                        cfg = const_str(x) or ""
            r.filters.append((path, P.make_cond(col, kind, "", neg=neg, lang=cfg, sql_value=sql_value)))
        elif name == "is_":
            word = "null" if isinstance(v, ast.Constant) and v.value is None else (const_str(v) or (str(v.value).lower() if isinstance(v, ast.Constant) else ""))
            r.filters.append((path, P.make_cond(col, "is", word or "«x»", neg=neg)))
        else:
            r.filters.append((path, P.make_cond(col, PY_OP.get(name, name), "", neg=neg, sql_value=sql_value)))

    @staticmethod
    def path_col(col: str, ft: str | None) -> tuple[tuple, str]:
        if ft:
            return tuple(ft.split(".")), col
        if "." in col and "->" not in col.split(".")[0]:
            parts = col.split(".")
            return tuple(parts[:-1]), parts[-1]
        return (), col

    def values(self, r: P.Request, body: ast.AST) -> None:
        rows = body.elts if isinstance(body, (ast.List, ast.Tuple)) else [body]
        if not all(isinstance(x, ast.Dict) and all(isinstance(k, ast.Constant) for k in x.keys) for x in rows) or not rows:
            r.lower(1, "the written values are only known at run time")
            r.body = "«" + src(body)[:60].replace("»", ">") + "»"
            return
        cols = list(dict.fromkeys(k.value for x in rows for k in x.keys))
        if any(k is None for x in rows for k in x.keys):
            r.lower(1, "some written columns come from a ** spread only known at run time")
        r.columns = cols
        r.values = [[lit(dict(zip([k.value for k in x.keys], x.values)).get(c)) if c in [k.value for k in x.keys] else "DEFAULT"
                     for c in cols] for x in rows]


def run(root: Path, project: Project):
    """(sites, stats, tables): the supabase-py / postgrest-py calls of the project."""
    stats = Stats(NAME)
    emitter = Emitter(stats)
    mods = [m for m in project.mods.values() if ("supabase" in m.text or "postgrest" in m.text)
            and (".table(" in m.text or ".from_(" in m.text or ".rpc(" in m.text)]
    if not mods:
        return [], stats, []
    from . import supabase_sql
    schema = supabase_sql.load(root).schema()
    for mod in mods:
        Finder(mod, schema, emitter, stats).visit(mod.tree)
    return emitter.sites, stats, []
