"""supabase-js query-builder chains as SQL sites (the SQL PostgREST runs: discover/postgrest.py).

A chain starts at `<client>.from('table')` (or `<client>.schema('s').from('table')`) followed by a builder step, or at
`<client>.rpc('fn', args)`, in a file of a package that depends on a `@supabase/*` package or imports one (or a module
of the project with "supabase" in its path, the usual wrapper of the client). Storage calls
(`supabase.storage.from('bucket')`), `Array.from` / `Buffer.from` and SQL builders' `db.select().from(t)` are left alone.

Steps read in order: select(cols, {count, head}), insert / upsert (values, {onConflict, ignoreDuplicates, count,
defaultToNull}), update(values), delete(); every filter (eq, neq, gt, gte, lt, lte, like, ilike, is, in, contains,
containedBy, overlaps, textSearch, match, not, or, filter, likeAnyOf / likeAllOf / ilikeAnyOf / ilikeAllOf; `rel.col`
filters an embedded resource, `{ referencedTable }` / `{ foreignTable }` too), order, limit, range, single,
maybeSingle; a later `.select()` after a write is its RETURNING. A chain kept in a variable gets the later
`q = q.eq(...)` / `q.order(...)` steps of the same function; a step under a condition is left out and said.
The table and the select string must be literals (or constants); values only known at run time are «run-time parts».
"""

from __future__ import annotations

import os
import re

from tree_sitter import Node

from . import orm_ts as o
from . import postgrest as P
from .orm_ts import mark_node, txt, unwrap
from .orm_ts_schema import climb, spine

NAME = "supabase"
FILTERS = {"eq", "neq", "gt", "gte", "lt", "lte", "like", "ilike", "is", "in", "contains", "containedBy", "overlaps",
           "textSearch", "match", "not", "or", "filter", "likeAnyOf", "likeAllOf", "ilikeAnyOf", "ilikeAllOf",
           "rangeGt", "rangeGte", "rangeLt", "rangeLte", "rangeAdjacent", "isDistinct", "regexMatch", "regexIMatch"}
WRITES = {"insert", "upsert", "update", "delete"}
SHAPE = {"order", "limit", "range", "single", "maybeSingle", "select"}
NO_OP = {"returns", "throwOnError", "abortSignal", "csv", "geojson", "explain", "overrideTypes", "setHeader", "then",
         "catch", "finally", "retry"}
JS_OP = {"contains": "cs", "containedBy": "cd", "overlaps": "ov", "rangeGt": "sr", "rangeGte": "nxl", "rangeLt": "sl",
         "rangeLte": "nxr", "rangeAdjacent": "adj", "isDistinct": "isdistinct", "regexMatch": "match", "regexIMatch": "imatch"}
FTS_TYPE = {"plain": "plfts", "phrase": "phfts", "websearch": "wfts"}
WRAPPER_IMPORT = re.compile(rb"""(?:\bfrom|\brequire\(|\bimport\()\s*['"][^'"\n]*supabase[^'"\n]*['"]""", re.I)
NOT_CLIENT = re.compile(r"Array|Buffer|Object|Set|Map|Promise|String|Iterator|Observable|Readable|Stream|\w+Array")
BUILDER_FROM = re.compile(r"select\w*|distinct\w*|count|with|\$with|set")


class Skip(Exception):
    pass


def _str(node: Node | None) -> str | None:
    return o.string_value(node)


def _args(call: Node) -> list[Node]:
    a = call.child_by_field_name("arguments")
    return [x for x in (a.named_children if a is not None else []) if x.type != "comment"]


class Library:
    name = NAME

    def __init__(self, ctx, root, files, stats):
        self.ctx, self.root, self.stats = ctx, root, stats
        self.active = True
        self._schema = None

    def wants(self, rel: str, src: bytes, deps) -> bool:
        # a client made by a module of the project (`import { createClient } from "@acme/supabase/server"`) counts too:
        # monorepo packages and app folders commonly wrap the client in a module named after it
        uses = (b"@supabase/" in src or any(str(d).startswith("@supabase/") for d in deps)
                or WRAPPER_IMPORT.search(src) is not None)
        return uses and (b".from(" in src or b".rpc(" in src)

    def prepare(self, wanted) -> None:
        pass

    def schema(self) -> P.Schema:
        if self._schema is None:
            from . import supabase_sql
            self._schema = supabase_sql.load(self.root).schema()
        return self._schema

    def sites(self, f) -> list:
        out, done = [], []
        tops = []
        for call in f.calls:
            fn = unwrap(call.child_by_field_name("function"))
            if fn is None or fn.type != "member_expression":
                continue
            prop = txt(fn.child_by_field_name("property"))
            if prop not in ("from", "rpc"):
                continue
            recv = unwrap(fn.child_by_field_name("object"))
            rt = txt(recv).replace(" ", "")
            if recv is None or rt.endswith(("storage", ".storage", "Storage")) or ".storage." in rt or ".channel(" in rt:
                continue
            # Array.from / Buffer.from / Uint8Array.from ..., and SQL builders' `db.select(...).from(table)`
            rf = unwrap(recv.child_by_field_name("function")) if recv.type == "call_expression" else None
            if (recv.type == "identifier" and NOT_CLIENT.fullmatch(rt)) or (
                    rf is not None and rf.type == "member_expression" and BUILDER_FROM.fullmatch(txt(rf.child_by_field_name("property")))):
                continue
            args = _args(call)
            if not args:
                continue
            top = climb(call)
            _b, steps = spine(top)
            names = [s[0] for s in steps]
            at = next((i for i, s in enumerate(steps) if s[2].id == call.id), -1)
            nxt = names[at + 1] if 0 <= at < len(names) - 1 else None
            if prop == "from" and nxt not in FILTERS | WRITES | SHAPE and not self._later_steps(f, top):
                continue
            if prop == "rpc" and not (_str(args[0]) or unwrap(args[0]).type == "identifier"):
                continue
            tops.append((call, top))
        tops.sort(key=lambda t: (t[1].start_byte, -t[1].end_byte))
        for base, top in tops:
            self.stats.see(NAME, f.test)
            line = top.start_point[0] + 1
            try:
                made = Chain(f, base, top, self.schema()).run()
            except (Skip, P.Untranslatable) as e:
                # `function readTable(table, col) { supabase.from(table)... }` called with literals in this file: one site
                # per call's values
                made = []
                for bound in (caller_values(f, top) if str(e).startswith("table chosen") else []):
                    try:
                        made += Chain(f, base, top, self.schema(), bound).run()
                    except (Skip, P.Untranslatable):
                        continue
                if not made:
                    self.stats.miss(NAME, f.test, str(e)[:120], f.rel, line)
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

    @staticmethod
    def _later_steps(f, top: Node) -> bool:
        return bool(Chain.held_in(top))


def caller_values(f, top: Node) -> list[dict]:
    """The literal arguments each call in this file passes to the function holding `top`, by parameter name
    ({param: value, "": call line}); [] when the function is not named or a call passes no literal."""
    from .typescript import func_name, params_of
    func = next(iter(f._scopes(top)), None)
    name = func_name(func) if func is not None else ""
    if not name:
        return []
    params = [txt(p.child_by_field_name("left") if p.type == "assignment_pattern" else p) for p in params_of(func)]
    out, seen = [], set()
    for call in f.calls:
        fn = unwrap(call.child_by_field_name("function"))
        if fn is None or fn.type != "identifier" or txt(fn) != name or (func.start_byte <= call.start_byte < func.end_byte):
            continue
        vals = {p: _str(a) for p, a in zip(params, _args(call))}
        vals = {p: v for p, v in vals.items() if v is not None and re.fullmatch(r"[\w.]+", v)}
        key = tuple(sorted(vals.items()))
        if vals and key not in seen:
            seen.add(key)
            out.append({**vals, "": str(call.start_point[0] + 1)})
    return out


class Chain:
    def __init__(self, f, base: Node, top: Node, schema: P.Schema, bound: dict | None = None):
        self.f, self.base, self.top, self.schema = f, base, top, schema
        self.req = P.Request()
        self.cond_skipped = 0
        self.bound = bound or {}

    @staticmethod
    def held_in(top: Node) -> str:
        p = top.parent
        while p is not None and p.type in o.UNWRAP:
            p = p.parent
        if p is not None and p.type == "variable_declarator":
            return txt(p.child_by_field_name("name"))
        return ""

    # -- values -------------------------------------------------------------------------------------------------
    def name_of(self, node: Node | None, what: str) -> str:
        s = _str(node)
        if s is None and node is not None and unwrap(node) is not None and unwrap(node).type == "identifier":
            s = self.bound.get(txt(unwrap(node)))
        if s is None and node is not None:
            try:
                r = self.f.resolve(unwrap(node), self.top)
            except Exception:
                r = None
            if r is not None and r.text and "«" not in r.text and not r.dynamic:
                s = r.text.strip()
        if s is None:
            raise Skip(f"{what} chosen at run time")
        return s

    def val(self, node: Node | None) -> str:
        return o.value(node) if node is not None else "NULL"

    def in_values(self, node: Node | None) -> str:
        items = o.array_items(node)
        if items is not None and items and all(o.literal(i) is not None for i in items):
            vals = []
            for i in items:
                s = _str(i)
                vals.append(s if s is not None else o.literal(i))
            return "'{" + ",".join(v.replace("'", "''") for v in vals) + "}'"
        return mark_node(unwrap(node) or node)

    def text_or_mark(self, node: Node | None) -> str:
        """A filter string (`.or('a.eq.1,b.gt.2')`): its text with ${...} as run-time parts; None-safe."""
        s = _str(node)
        if s is not None:
            return s
        n = unwrap(node)
        if n is not None and n.type == "template_string":
            parts = []
            for c in n.children:
                if c.type == "string_fragment":
                    parts.append(txt(c))
                elif c.type == "template_substitution":
                    parts.append(o.mark(txt(c)[2:-1]))
            return "".join(parts)
        try:
            r = self.f.resolve(n, self.top)
        except Exception:
            r = None
        if r is not None and r.text:
            return r.text
        raise Skip("filter string built at run time")

    @staticmethod
    def path_col(col: str, opts: dict) -> tuple[tuple, str]:
        ref = opts.get("referencedTable") or opts.get("foreignTable")
        if ref:
            return tuple(ref.split(".")), col
        if "." in col and "->" not in col.split(".")[0]:
            parts = col.split(".")
            return tuple(parts[:-1]), parts[-1]
        return (), col

    def opts(self, node: Node | None) -> dict:
        obj = o.as_object(self.f, node, self.top) if node is not None else None
        out = {}
        for k, v in (obj.entries if obj is not None else []):
            s = _str(v)
            lit = o.literal(v)
            out[k] = s if s is not None else (lit if lit is not None else mark_node(v))
        return out

    # -- steps --------------------------------------------------------------------------------------------------
    def steps(self) -> list[tuple[str, list[Node], Node]]:
        _b, steps = spine(self.top)
        at = next((i for i, s in enumerate(steps) if s[2].id == self.base.id), 0)
        out = steps[at:]
        name = self.held_in(self.top)
        if name and re.fullmatch(r"[\w$]+", name):
            out += self.later(name)
        return out

    def later(self, name: str) -> list:
        func = next(iter(self.f._scopes(self.top)), None)
        if func is None:
            return []
        p = self.top
        found = []
        stack = [func]
        budget = o.SETTINGS["orm_max_chain_statements"] * 50
        while stack and budget > 0:
            n = stack.pop()
            budget -= 1
            if n.end_byte <= self.top.end_byte:
                continue
            if n.type == "call_expression":
                b, steps = spine(n)
                if b is not None and b.type == "identifier" and txt(b) == name and steps:
                    cond = o._conditional_between(n, func)
                    for s in steps:
                        found.append((s[2].start_byte, s, cond))
                    continue
            if n is not func and n.type in o.FUNC_TYPES:
                continue
            stack.extend(n.children)
        found.sort(key=lambda x: x[0])
        out = []
        for _b, s, cond in found:
            if s[0] in NO_OP or s[0] not in FILTERS | WRITES | SHAPE:
                continue
            if cond:
                self.cond_skipped += 1
                continue
            out.append(s)
        del p
        return out

    def run(self) -> list:
        r = self.req
        steps = self.steps()
        first, args, _c = steps[0]
        if first == "rpc":
            r.method = "rpc"
            r.table = self.name_of(args[0], "function name")
            if len(args) > 1:
                obj = o.as_object(self.f, args[1], self.top)
                if obj is None or obj.extra:
                    r.args_runtime = txt(args[1])
                else:
                    r.args = [(k, self.val(v)) for k, v in obj.entries]
                if len(args) > 2:
                    op = self.opts(args[2])
                    r.count = (op.get("count") or "").strip("'")
                    r.head = op.get("head") == "TRUE"
        else:
            r.table = self.name_of(args[0], "table")
        schema_name = ""
        _b, all_steps = spine(self.top)
        idx = next((i for i, s in enumerate(all_steps) if s[2].id == self.base.id), 0)
        if idx > 0 and all_steps[idx - 1][0] == "schema" and all_steps[idx - 1][1]:
            schema_name = _str(all_steps[idx - 1][1][0]) or ""
        if schema_name and "." not in r.table:
            r.table = f"{schema_name}.{r.table}"
        for name, a, _call in steps[1:]:
            self.apply(name, a)
        if self.cond_skipped:
            r.lower(1, f"{self.cond_skipped} step(s) applied under a condition left out")
        made = P.translate(r, self.schema)
        line_node = self.top
        sites = []
        for op, sql in made:
            notes = list(r.notes)
            if op == "count":
                notes.append("the count PostgREST adds for count: 'exact' beside a range (pgrst_source_count)")
            elif op == "select":
                notes.append("PostgREST wraps the read in WITH pgrst_source AS (...) and aggregates it as JSON (not written)")
            if self.bound:
                notes.append(f"the table as the call at line {self.bound['']} gives it")
            site = o.make_site(self.f, line_node, f"supabase.{steps[0][0]}", "postgres", sql, line_node, library=NAME,
                               table=r.table, operation="select" if op == "count" else op,
                               confidence=o.CONFIDENCE[r.level], notes=notes)
            site.orm["mechanism"] = "postgrest"
            if self.bound:
                # the caller's literal arguments this site was read with (`bound[""]`: the call's line)
                site.orm["bound"] = dict(self.bound)
            if r.count:
                site.orm["count"] = r.count
            sites.append(site)
        return sites

    def apply(self, name: str, a: list[Node]) -> None:
        r = self.req
        if name in NO_OP:
            return
        if name == "select":
            try:
                r.select = self.name_of(a[0], "select list") if a else "*"
            except Skip:
                # the columns are chosen at run time; the rows read are not: shown as every column
                r.select = "*"
                r.lower(1, "select list chosen at run time: every column shown")
            if len(a) > 1:
                op = self.opts(a[1])
                r.count = (op.get("count") or "").strip("'") or r.count
                r.head = op.get("head") == "TRUE" or r.head
            if r.method == "select" and r.count and r.count not in ("exact", "planned", "estimated"):
                r.lower(1, "count mode chosen at run time")
                r.count = "exact"
            return
        if name in WRITES:
            r.method = name
            if name in ("insert", "upsert", "update") and a:
                self.values(a[0])
            op = self.opts(a[1] if name != "delete" and len(a) > 1 else (a[0] if name == "delete" and a else None))
            r.count = (op.get("count") or "").strip("'") or r.count
            if name == "upsert":
                oc = (op.get("onConflict") or "").strip("'")
                if oc.startswith("«"):
                    r.lower(1, "onConflict chosen at run time")
                elif oc:
                    r.on_conflict = [c.strip() for c in oc.split(",") if c.strip()]
                r.ignore_duplicates = op.get("ignoreDuplicates") == "TRUE"
            return
        if name == "order":
            col = self.name_of(a[0], "order column") if a else ""
            op = self.opts(a[1]) if len(a) > 1 else {}
            path, col = self.path_col(col, {k: v.strip("'") for k, v in op.items() if k in ("referencedTable", "foreignTable")})
            asc = op.get("ascending") != "FALSE" if "ascending" in op else True
            if "ascending" in op and op["ascending"].startswith("«"):
                r.lower(1, "order direction chosen at run time")
            nulls = None
            if "nullsFirst" in op:
                nulls = op["nullsFirst"] == "TRUE"
            r.order.append((path, col, asc, nulls))
            return
        if name == "limit":
            op = self.opts(a[1]) if len(a) > 1 else {}
            ref = (op.get("referencedTable") or op.get("foreignTable") or "").strip("'")
            path = tuple(ref.split(".")) if ref else ()
            cur = r.limits.get(path, (None, None))
            r.limits[path] = (self.val(a[0]) if a else None, cur[1])
            return
        if name == "range":
            if len(a) < 2:
                raise Skip("range() without both ends")
            op = self.opts(a[2]) if len(a) > 2 else {}
            ref = (op.get("referencedTable") or op.get("foreignTable") or "").strip("'")
            path = tuple(ref.split(".")) if ref else ()
            lo = o.literal(a[0]) or o.norm_expr(txt(a[0]))
            hi = o.literal(a[1]) or o.norm_expr(txt(a[1]))
            r.limits[path] = P.range_limit(lo, hi)
            return
        if name in ("single", "maybeSingle"):
            r.single = True
            return
        self.filter(name, a)

    def filter(self, name: str, a: list[Node]) -> None:
        r = self.req
        if name == "match":
            obj = o.as_object(self.f, a[0], self.top) if a else None
            if obj is None:
                raise Skip("match() object built at run time")
            for k, v in obj.entries:
                path, col = self.path_col(k, {})
                r.filters.append((path, P.make_cond(col, "eq", "", sql_value=self.val(v))))
            return
        if name == "or":
            text = self.text_or_mark(a[0]) if a else ""
            op = self.opts(a[1]) if len(a) > 1 else {}
            ref = (op.get("referencedTable") or op.get("foreignTable") or "").strip("'")
            r.filters.append((tuple(ref.split(".")) if ref else (), P.parse_logic(text, "OR")))
            return
        if not a:
            raise Skip(f"{name}() without arguments")
        col = self.name_of(a[0], "filter column")
        path, col = self.path_col(col, {})
        if name in ("not", "filter"):
            if len(a) < 3:
                raise Skip(f"{name}() without an operator and a value")
            opname = self.name_of(a[1], "filter operator")
            neg = name == "not"
            if opname.startswith("not."):
                neg, opname = not neg, opname[4:]
            s = _str(a[2])
            if opname == "in" and s is None:
                r.filters.append((path, P.make_cond(col, "in", "", neg=neg, sql_value=self.in_values(a[2]))))
            elif s is not None:
                r.filters.append((path, P.make_cond(col, opname, s, neg=neg)))
            else:
                r.filters.append((path, P.make_cond(col, opname, "", neg=neg, sql_value=self.val(a[2]))))
            return
        v = a[1] if len(a) > 1 else None
        if name == "in":
            r.filters.append((path, P.make_cond(col, "in", "", sql_value=self.in_values(v))))
        elif name == "is":
            lit = o.literal(v) or ""
            r.filters.append((path, P.make_cond(col, "is", lit.strip("'"))))
        elif name == "textSearch":
            op = self.opts(a[2]) if len(a) > 2 else {}
            kind = FTS_TYPE.get((op.get("type") or "").strip("'"), "fts")
            cfg = (op.get("config") or "").strip("'")
            r.filters.append((path, P.make_cond(col, kind, "", lang=cfg if cfg and not cfg.startswith("«") else "",
                                                sql_value=self.val(v))))
        elif name in ("likeAnyOf", "likeAllOf", "ilikeAnyOf", "ilikeAllOf"):
            base = "ilike" if name.startswith("i") else "like"
            quant = "any" if name.endswith("AnyOf") else "all"
            r.filters.append((path, P.make_cond(col, f"{base}({quant})", "", sql_value=self.in_values(v))))
        elif name in ("contains", "containedBy", "overlaps") and unwrap(v) is not None and unwrap(v).type == "array":
            r.filters.append((path, P.make_cond(col, JS_OP[name], "", sql_value=self.in_values(v))))
        else:
            r.filters.append((path, P.make_cond(col, JS_OP.get(name, name), "", sql_value=self.val(v))))

    def values(self, node: Node) -> None:
        r = self.req
        n = unwrap(node)
        rows = o.array_items(n) if n is not None and n.type == "array" else None
        objs = []
        for item in (rows if rows is not None else [n]):
            obj = o.as_object(self.f, item, self.top)
            if obj is None:
                objs = None
                break
            objs.append(obj)
        if not objs:
            r.lower(1, "the written values are only known at run time")
            r.columns = []
            r.body = mark_node(n)
            r.one_row = self.one_object(n)
            return
        cols = list(dict.fromkeys(k for ob in objs for k in ob.keys()))
        if any(ob.extra for ob in objs):
            r.lower(1, "some written columns come from a spread only known at run time")
        r.columns = cols
        r.values = [[self.val(ob.get(c)) if ob.get(c) is not None else "DEFAULT" for c in cols] for ob in objs]

    def one_object(self, n: Node | None) -> bool:
        """A body named by a parameter or variable whose declared type is not a list: one row (supabase-js writes an
        object as one row, an array as many). No declared type, `any` or a type that can be a list: not known."""
        if n is None or n.type != "identifier":
            return False
        from .typescript import params_of
        name, ann = txt(n), None
        try:
            decl = self.f._decl(name, n)
        except Exception:       # noqa: BLE001
            decl = None
        if decl is not None and decl[0].type == "variable_declarator":
            ann = decl[0].child_by_field_name("type")
        else:
            for func in self.f._scopes(n):
                p = next((p for p in params_of(func) if p.type == "identifier" and txt(p) == name), None)
                if p is not None:
                    ann = p.parent.child_by_field_name("type") if p.parent is not None else None
                    break
                state = self.state_type(func, name)
                if state is not None:
                    return state
        t = txt(ann).lstrip(":").strip() if ann is not None else ""
        return self.not_a_list(t)

    @staticmethod
    def not_a_list(t: str) -> bool:
        return bool(t) and not re.search(r"\[\s*\]|\b(?:Readonly)?Array\s*<|^\[|\b(?:any|unknown)\b", t)

    def state_type(self, func: Node, name: str) -> bool | None:
        """React state `const [name, setName] = useState<T>(init)` in `func`: one object when T is not a list, or with no
        T when `init` is an object literal. None when `name` is not such a state."""
        stack = [func.child_by_field_name("body")]
        while stack:
            x = stack.pop()
            if x is None or (x is not func.child_by_field_name("body") and x.type in o.FUNC_TYPES):
                continue
            if x.type == "variable_declarator":
                pat, val = x.child_by_field_name("name"), unwrap(x.child_by_field_name("value"))
                first = pat.named_children[0] if pat is not None and pat.type == "array_pattern" and pat.named_children else None
                if first is not None and txt(first) == name and val is not None and val.type == "call_expression" \
                        and txt(val.child_by_field_name("function")).split(".")[-1] == "useState":
                    targs = val.child_by_field_name("type_arguments")
                    if targs is not None:
                        return self.not_a_list(txt(targs)[1:-1].strip())
                    args = val.child_by_field_name("arguments")
                    init = unwrap(args.named_children[0]) if args is not None and args.named_children else None
                    return init is not None and init.type == "object"
                continue
            stack.extend(x.named_children)
        return None
