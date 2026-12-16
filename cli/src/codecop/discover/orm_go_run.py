"""The pass that finds ORM and builder statements in the parsed Go files of one run: where a library call
executes, wrappers and their callers, row-loading calls inside loops, the model tables, and the counts that
go into the inventory summary. The translation itself is in orm_go.py."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field

from tree_sitter import Node, Query, QueryCursor

from .base import RawSite, trim
from .go import FUNC_DECL, LANG, GoFile, _strip_parens, _txt, call_args, callee_name, param_names, param_type
from . import orm_ent
from . import orm_go as O
from . import orm_go_types as T
from .orm_go import (ALL_TERMINALS, ASSOC_TERMINALS, DEFER_CLOSE, DEFER_OPEN, EMPTY, ENT_BUILD, ENT_TERMINALS, EXECUTOR,
                     RAW_TERMINALS, TERMINALS, TOK, TOKEN, TRANSLATED, Cond, Ev, OrmSite, Q, Stmt, Template, Unresolved,
                     chain_of, marker, render)
from .orm_go_types import Model, TypeRef, Types


FOR_LOOPS = Query(LANG, "(for_statement) @f")


def _fill(text: str, fills: dict[str, str]) -> str:
    """Put a caller's conditions where a wrapper's condition parameters stood; an empty one leaves no trace."""
    if TOK not in text:
        return text
    out = TOKEN.sub(lambda m: fills.get(m.group(0), m.group(0)) or EMPTY, text)
    if EMPTY in out:
        hole = rf"\(*{DEFER_OPEN}?{EMPTY}{DEFER_CLOSE}?\)*"
        out = re.sub(rf"\s+AND\s+{hole}", "", out)
        out = re.sub(rf"{hole}\s+AND\s+", "", out)
        out = re.sub(hole, "", out)
    return out


def finalize(sql: str) -> str:
    """Wrapper tokens nobody filled become run-time parts; deferred conditional predicates become markers."""
    sql = TOKEN.sub(lambda m: marker(m.group(2) if m.group(1) == "P" else m.group(2) + "()"), sql)
    sql = re.sub(rf"{DEFER_OPEN}([^{DEFER_CLOSE}]*){DEFER_CLOSE}", lambda m: marker(m.group(1)), sql)
    sql = sql.replace(EMPTY, "")
    sql = re.sub(r"\s+WHERE\s*(?=$|GROUP BY|ORDER BY|LIMIT)", " ", sql)
    return sql.strip()


class Run(Ev):
    """One pass over the parsed Go files of a repository."""

    def __init__(self, ctx, types: Types):
        super().__init__(ctx, types)
        self.site_calls: set[tuple[str, int]] = set()
        self._calls_by_func: dict[str, dict[int, list[Node]]] = {}
        self._reach_memo: dict[int, list[tuple[OrmSite, int]]] = {}
        self._done: set[tuple[str, int, int]] = set()
        self._loop_bodies: dict[str, list[tuple[int, int, Node]]] = {}
        self.wrappers_found = 0
        self.ent_schema: orm_ent.Schema | None = None      # read once, on the first ent call

    # ---- a statement of the library, found ------------------------------------------------------
    def body_loop(self, gf: GoFile, node: Node) -> Node | None:
        """The innermost `for` whose body (not its header) holds the node. Function declarations do not nest,
        so a loop body that holds the node is in the node's own function (a closure in a loop counts)."""
        bodies = self._loop_bodies.get(gf.rel)
        if bodies is None:
            bodies = []
            if b"for " in gf.src:
                for loop in QueryCursor(FOR_LOOPS).captures(gf.root).get("f", []):
                    body = loop.child_by_field_name("body")
                    if body is not None:
                        bodies.append((body.start_byte, body.end_byte, loop))
            bodies.sort(key=lambda b: b[0])
            self._loop_bodies[gf.rel] = bodies
        best = None
        pos = node.start_byte
        for start, end, loop in bodies:
            if start > pos:
                break
            if pos < end and node.end_byte <= end:
                best = loop
        return best

    @staticmethod
    def sink_text(call: Node, name: str) -> str:
        root, ops = chain_of(call)
        if not ops:
            return trim(_txt(call.child_by_field_name("function") or call), 80)
        head = ""
        if root is not None:
            head = _txt(root.child_by_field_name("function") or root) if root.type == "call_expression" else _txt(root)
        head = trim(head.split("(")[0], 48)
        return f"{head}.{name}" if head else name

    def visit(self, gf: GoFile, call: Node) -> None:
        fn = call.child_by_field_name("function")
        name, recv, _dotted = callee_name(fn)
        if not name or recv is None:
            return
        args = call_args(call)
        if name in ALL_TERMINALS or name in ASSOC_TERMINALS:
            base = self.eval(gf, recv, call, None)
            if isinstance(base, Q):
                lib = base.lib
                if name in TERMINALS.get(lib, ()) or (base.assoc and name in ASSOC_TERMINALS):
                    if lib in ("squirrel", "bun", "goqu") and self._inner_terminal(call, lib):
                        return
                    self.finish(base, name, args, call, gf)
                    return
                if name in RAW_TERMINALS.get(lib, ()):
                    if not gf.test:
                        self.stats.raw[lib] += 1      # the SQL is a string: the Go extractor reports it
                    return
        if EXECUTOR.search(name):
            for a in args:
                a = _strip_parens(a)
                if a is None or a.type not in ("identifier", "call_expression", "selector_expression"):
                    continue
                v = self.eval(gf, a, call, None)
                if isinstance(v, Q) and v.lib in ("squirrel", "sqlbuilder", "xbuilder", "goqu") and "factory" not in v.flags:
                    self.finish(v, name, args, call, gf)
                    return
        if "ent" in self.types.libs and (name in ENT_TERMINALS or name in orm_ent.TERMINALS or name in orm_ent.GETS):
            root, ops = chain_of(call)
            built = any(op in ENT_BUILD for op, _a, _c in ops[:-1])
            if not any("ent" in p.split("/") for p in gf.imports.values()) or orm_ent.GENERATED.encode() in gf.src[:400]:
                return                 # ent's own generated code runs these chains for the application: not its statements
            if self.ent_schema is None:
                self.ent_schema = orm_ent.Schema(self.ctx)
            if name in orm_ent.GETS and not built:
                # client.Scan.Get(ctx, id): a read by id; counted only when the receiver is an entity's client
                if root is None or root.type != "selector_expression" or _txt(root.child_by_field_name("field")) not in self.ent_schema.by_name:
                    return
            elif not built and not (root is not None and root.type == "identifier"
                                    and (name in orm_ent.TERMINALS or name in orm_ent.WRITE_TERMINALS)):
                return
            if not built and name not in orm_ent.GETS and orm_ent._builder_ops(gf, root, call, self.ent_schema) is None:
                return                 # a terminal on a value that is not an ent builder
            if not self.ent_schema:
                self.count("ent", gf, call, "no generated ent package found")
                return
            try:
                got = orm_ent.translate(self.ent_schema, gf, call, root, ops)
            except orm_ent.Untranslated as e:
                self.count("ent", gf, call, str(e))
                return
            (self.stats.seen_tests if gf.test else self.stats.seen)["ent"] += 1
            stmts = [Stmt(sql, op, target, "medium" if any("run-time part" in n for n in notes) else "high", notes, self.ent_schema.dialect)
                     for sql, op, target, notes in got]
            self.emit(gf, call, stmts, "ent", self.sink_text(call, name))

    @staticmethod
    def _inner_terminal(call: Node, lib: str) -> bool:
        """`q.QueryRow().Scan(&x)`: the inner call is reported with the outer one."""
        p = call.parent
        if p is None or p.type != "selector_expression" or p.parent is None or p.parent.type != "call_expression":
            return False
        fld = p.child_by_field_name("field")
        return fld is not None and _txt(fld) in TERMINALS.get(lib, ())

    def count(self, lib: str, gf: GoFile, call: Node, reason: str) -> None:
        (self.stats.seen_tests if gf.test else self.stats.seen)[lib] += 1
        if not gf.test:
            reason, _, detail = reason.partition(" | ")
            self.stats.reasons[lib][reason] += 1
            self.stats.untranslated.append((lib, gf.rel, call.start_point[0] + 1, reason, detail))

    def finish(self, q: Q, name: str, args: list[Node], call: Node, gf: GoFile) -> None:
        lib = q.lib
        if lib not in TRANSLATED:
            self.count(lib, gf, call, "library not translated")
            return
        try:
            stmts = self.statements(q, name, args, call, gf)
        except Unresolved as e:
            if str(e) == "wrapper":
                func = gf._enclosing(call, FUNC_DECL)
                if func is not None:
                    self.add_template(Template(gf, func, q, name, args, call, lib))
                    self.site_calls.add((gf.rel, call.start_byte))
                    return
                e = Unresolved("the model is a parameter of an anonymous function")
            self.count(lib, gf, call, str(e))
            return
        (self.stats.seen_tests if gf.test else self.stats.seen)[lib] += 1
        before = len(self.sites)
        self.emit(gf, call, stmts, lib, self.sink_text(call, name))
        if name in ("ToSql", "MustSql", "Build", "BuildWithFlavor", "ToSQL", "ToBoundSQL"):
            p = call.parent
            if p is not None and p.type == "expression_list" and p.parent is not None \
                    and p.parent.type in ("short_var_declaration", "assignment_statement"):
                left = p.parent.child_by_field_name("left")
                if left is not None and left.named_children and left.named_children[0].type == "identifier":
                    self.replaced.add((gf.rel, gf.symbol(call), _txt(left.named_children[0])))
                    if len(self.sites) > before:      # the site that now stands for the call the variable goes to
                        self.replaced_by.setdefault((gf.rel, gf.symbol(call), _txt(left.named_children[0])), self.sites[before])

    def emit(self, gf: GoFile, call: Node, stmts: list[Stmt], lib: str, sink: str, notes: list[str] | None = None,
             in_loop: bool | None = None, loop_copy: bool = False) -> None:
        func = gf._enclosing(call, FUNC_DECL)
        loop = self.body_loop(gf, call) is not None if in_loop is None else in_loop
        wrote = False
        for st in stmts:
            sql = finalize(st.sql)
            if not sql:
                continue
            wrote = True
            orm = {"library": lib, "model_or_table": st.target, "operation": st.operation, "confidence": st.confidence}
            all_notes = (notes or []) + st.notes
            if all_notes:
                orm["notes"] = "; ".join(dict.fromkeys(all_notes))
            if lib in ("bun", "local_builder"):
                orm["mechanism"] = "query_builder"
            elif lib == "ent":
                orm["mechanism"] = "orm_api_in_loop" if loop else "orm_api"
            receiver = gf.ctx.handles.receiver_driver(gf, func)
            engine = st.engine or receiver or gf.file_engine()
            site = OrmSite(
                file=gf.rel, line=call.start_point[0] + 1, end_line=call.end_point[0] + 1, language="go", kind="call",
                sink=sink, symbol=gf.symbol(call), sql=sql, resolution="orm", expr=trim(_txt(call)), in_loop=loop,
                engine_hint=engine, is_test=gf.test, known_sink=True, orm=orm,
                engine_evidence={"basis": "receiver"} if receiver and receiver == engine else None)
            self.sites.append(site)
            if not gf.test:
                self.stats.statements[lib] += 1
            if func is not None and not loop_copy:
                self.by_func[(gf.rel, func.id)].append(site)
        if wrote and not gf.test and not loop_copy:
            self.stats.emitted[lib] += 1
        self.site_calls.add((gf.rel, call.start_byte))

    # ---- wrappers ----------------------------------------------------------------------------
    def add_template(self, t: Template) -> None:
        nm = t.func.child_by_field_name("name")
        if nm is None:
            return
        self.templates[(t.gf.rel, t.func.id)].append(t)
        self.template_names.add(_txt(nm))
        self.wrappers_found += 1

    def instantiate(self) -> None:
        for _ in range(max(O.WRAPPER_ROUNDS, 1)):
            before = self.wrappers_found
            names = set(self.template_names)
            for gf in self.files():
                for call in gf.calls:
                    name = callee_name(call.child_by_field_name("function"))[0]
                    if name not in names:
                        continue
                    try:
                        hit = self.types.callee(gf, call)
                        if hit is None:
                            continue
                        for t in list(self.templates.get((hit[0].rel, hit[1].id), ())):
                            key = (gf.rel, call.start_byte, id(t))
                            if key in self._done:
                                continue
                            self._done.add(key)
                            self._instantiate(gf, call, t)
                    except Exception:      # one odd call must not stop the inventory
                        self.stats.errors += 1
            if self.wrappers_found == before:
                break

    def _bind(self, gf: GoFile, call: Node, func: Node) -> dict:
        bind: dict = {}
        tps = self.types.type_params(func)
        for p, g in zip(tps, T.call_type_args(call)):
            bind[("typeparam", p)] = [TypeRef(g, gf)]
        names = param_names(func)
        params = func.child_by_field_name("parameters")
        variadic = bool(params is not None and params.named_children
                        and params.named_children[-1].type == "variadic_parameter_declaration")
        args = call_args(call)
        for i, pname in enumerate(names):
            if not pname:
                continue
            vals = args[i:] if variadic and i == len(names) - 1 else args[i:i + 1]
            bind[("param", pname)] = [(gf, a, call) for a in vals]
            ptype = param_type(func, pname)
            for p in tps:          # a type parameter the arguments decide: `func Load[T any](bean *T)`
                if ("typeparam", p) not in bind and vals and re.search(rf"\b{re.escape(p)}\b", ptype):
                    ref = self.types.type_of(gf, vals[0], call)
                    arg = _strip_parens(vals[0])
                    if ref is None and arg is not None and arg.type == "func_literal" and ptype.startswith("func("):
                        # `db.Iterate(ctx, cond, func(ctx context.Context, row *Spec) error {...})`: the callback's parameter
                        want = T.type_args("[" + ptype[5: ptype.rfind(")")] + "]") if ptype.count("(") == 1 else []
                        params = arg.child_by_field_name("parameters")
                        given = []
                        for q in (params.named_children if params is not None else ()):
                            typ = q.child_by_field_name("type")
                            given.extend([_txt(typ) if typ is not None else ""] * max(1, len(q.children_by_field_name("name"))))
                        for w, g in zip(want, given):
                            if re.search(rf"\b{re.escape(p)}\b", w) and g:
                                ref = TypeRef(g, gf)
                                break
                    if ref is not None:
                        bind[("typeparam", p)] = [TypeRef(T.base_type(ref.text)[0], ref.gf)]
        return bind

    def _open_tokens(self, gf: GoFile, call: Node, bind: dict, lib: str) -> bool:
        """True when what this caller passes is itself a parameter of the caller: a wrapper of the wrapper."""
        func = gf._enclosing(call, FUNC_DECL)
        if func is None:
            return False
        tps = set(self.types.type_params(func))
        for values in bind.values():
            for b in values:
                if isinstance(b, TypeRef):
                    if T.base_type(b.text)[0] in tps:
                        return True
                elif self.model_token(b[0], b[1], b[2]) is not None and self.types.model(self.types.type_of(b[0], b[1], b[2]), lib) is None:
                    return True
        return False

    def _fills(self, gf: GoFile, call: Node, t: Template, bind: dict) -> dict[str, str]:
        fills: dict[str, str] = {}
        for m in TOKEN.finditer(t.q.all_text()):
            if m.group(0) in fills:
                continue
            kind, body = m.group(1), m.group(2)
            pname, _, method = body.partition(".")
            vals = bind.get(("param", pname)) or []
            if not vals:
                continue
            _g, arg, _a = vals[0]
            a = _strip_parens(arg)
            if a is not None and a.type == "nil":
                fills[m.group(0)] = ""
                continue
            if kind == "P":
                v = self.eval(gf, arg, call, None)
                if isinstance(v, Cond):
                    fills[m.group(0)] = v.text
                elif isinstance(v, Q) and render(v):
                    fills[m.group(0)] = f"({render(v)})"
                else:
                    fills[m.group(0)] = self.text(gf, arg, call)
                continue
            hit = self.types.method(self.types.type_of(gf, arg, call), method)
            v = None
            if hit is not None and hit[1].type in FUNC_DECL:
                v = self._inline(hit[0], hit[1], {}, 0)
                if v is None:
                    v = self._returned_text(hit[0], hit[1])
            fills[m.group(0)] = v.text if isinstance(v, Cond) else v if isinstance(v, str) else marker(f"{_txt(arg)}.{method}()")
        return fills

    @staticmethod
    def _returned_text(cgf: GoFile, func: Node) -> str | None:
        """The string a method returns, when it has one return and that is a string the source decides."""
        body = func.child_by_field_name("body")
        returns = []
        stack = [body] if body is not None else []
        while stack:
            n = stack.pop()
            if n.type == "return_statement":
                returns.append(n)
            elif n.type != "func_literal":
                stack.extend(n.children)
        if len(returns) != 1 or not returns[0].named_children or not returns[0].named_children[0].named_children:
            return None
        res = cgf.resolve(returns[0].named_children[0].named_children[0], returns[0], 0)
        return res.text if res is not None and not res.dynamic else None

    def _instantiate(self, gf: GoFile, call: Node, t: Template) -> None:
        bind = self._bind(gf, call, t.func)
        fills = self._fills(gf, call, t, bind)
        q = t.q.clone()
        q.map_text(lambda text: _fill(text, fills))
        needed = self._needed(t)
        if self._open_tokens(gf, call, {k: v for k, v in bind.items() if k in needed}, t.lib):
            outer = gf._enclosing(call, FUNC_DECL)
            if outer is not None and outer.id != t.func.id:
                nested = Template(gf, outer, q, t.name, t.args, t.call, t.lib)
                nested.inner = (t, bind)                      # resolved when the outer function's caller is known
                self.add_template(nested)
                self.site_calls.add((gf.rel, call.start_byte))
            return
        self.stats.wrapper_calls += 1
        base, full = t, bind
        chain = []
        while getattr(base, "inner", None) is not None:
            inner_t, inner_bind = base.inner
            chain.append(inner_bind)
            base = inner_t
        for inner_bind in chain:                               # from the outermost wrapper inwards
            full = self._compose(inner_bind, full)
        try:
            stmts = self.statements(q, base.name, base.args, base.call, base.gf, full)
        except Unresolved as e:
            self.count(t.lib, gf, call, "wrapper call: " + ("the caller's model is not known" if str(e) == "wrapper" else str(e)))
            return
        (self.stats.seen_tests if gf.test else self.stats.seen)[t.lib] += 1
        fn = call.child_by_field_name("function")
        where = f"{base.gf.rel}:{base.call.start_point[0] + 1}"
        self.emit(gf, call, stmts, t.lib, trim(_txt(fn) if fn is not None else "", 80),
                  notes=[f"through the wrapper {base.gf.symbol(base.call)} ({where})"])

    def _needed(self, t: Template) -> set:
        """The tokens a template's statement depends on: the wrapper's `any` parameters and type parameters."""
        out = set()
        func = t.func
        for pname in param_names(func):
            if pname and T.base_type(param_type(func, pname))[0] in ("any", "interface{}"):
                out.add(("param", pname))
        for p in self.types.type_params(func):
            out.add(("typeparam", p))
        return out

    def _compose(self, inner_bind: dict, outer_bind: dict) -> dict:
        """Bindings of an inner wrapper, with the values that were the outer wrapper's own parameters replaced
        by what the outer wrapper's caller passed."""
        out: dict = {}
        for tok, values in inner_bind.items():
            new = []
            for b in values:
                if isinstance(b, TypeRef):
                    hit = outer_bind.get(("typeparam", T.base_type(b.text)[0]))
                    new.extend(hit if hit else [b])
                else:
                    tk = self.model_token(b[0], b[1], b[2])
                    hit = outer_bind.get(tk) if tk is not None else None
                    new.extend(hit if hit else [b])
            out[tok] = new
        return out

    # ---- loops -------------------------------------------------------------------------------
    def calls_in(self, gf: GoFile, func: Node) -> list[Node]:
        got = self._calls_by_func.get(gf.rel)
        if got is None:
            got = defaultdict(list)
            for c in gf.calls:
                f = gf._enclosing(c, FUNC_DECL)
                if f is not None:
                    got[f.id].append(c)
            self._calls_by_func[gf.rel] = got
        return got.get(func.id, [])

    def reach(self, cgf: GoFile, func: Node, hops: int, seen: frozenset = frozenset()) -> list[tuple[OrmSite, int]]:
        """Reads that run when a function is called: its own, and those of functions it calls with certainty."""
        key = (func.id, hops)
        if key in self._reach_memo:
            return self._reach_memo[key]
        out: list[tuple[OrmSite, int]] = [(s, 0) for s in self.by_func.get((cgf.rel, func.id), ())
                                          if s.orm and s.orm["operation"] in ("select", "count", "exist", "sum")]
        if hops > 0:
            for c in self.calls_in(cgf, func):
                if (cgf.rel, c.start_byte) in self.site_calls:
                    continue
                hit = self.types.callee(cgf, c)
                if hit is None or hit[1].type not in FUNC_DECL or hit[1].id in seen or hit[1].id == func.id:
                    continue
                out.extend((s, d + 1) for s, d in self.reach(hit[0], hit[1], hops - 1, seen | {func.id}))
        if not seen:
            self._reach_memo[key] = out
        return out

    def files(self) -> list[GoFile]:
        return [gf for gf in self.ctx.files.values() if O.IN_TESTS or not gf.test]

    def _loader_names(self) -> set[str]:
        """Names of functions that may reach a read within the hop limit: only calls to these are resolved."""
        by_file = {gf.rel: gf for gf in self.ctx.files.values()}
        names: set[str] = set()
        for (rel, fid), sites in self.by_func.items():
            if not any(s.orm and s.orm["operation"] in ("select", "count", "exist", "sum") for s in sites):
                continue
            gf = by_file.get(rel)
            for n in (gf.root.named_children if gf is not None else ()):
                if n.id == fid:
                    nm = n.child_by_field_name("name")
                    if nm is not None:
                        names.add(_txt(nm))
        for _ in range(max(O.LOOP_HOPS - 1, 0)):
            more: set[str] = set()
            for gf in self.ctx.files.values():
                if gf.test and not O.IN_TESTS:
                    continue
                for n in gf.root.named_children:
                    if n.type not in FUNC_DECL:
                        continue
                    nm = n.child_by_field_name("name")
                    if nm is None or _txt(nm) in names:
                        continue
                    if any(callee_name(c.child_by_field_name("function"))[0] in names for c in self.calls_in(gf, n)):
                        more.add(_txt(nm))
            if not more:
                break
            names |= more
        return names

    def loop_sites(self) -> None:
        if O.LOOP_HOPS <= 0:
            return
        names = self._loader_names()
        for gf in self.files():
            for call in gf.calls:
                if callee_name(call.child_by_field_name("function"))[0] not in names:
                    continue
                loop = self.body_loop(gf, call)
                if loop is None or (gf.rel, call.start_byte) in self.site_calls:
                    continue
                try:
                    hit = self.types.callee(gf, call)
                    if hit is None or hit[1].type not in FUNC_DECL:
                        continue
                    found = self.reach(hit[0], hit[1], O.LOOP_HOPS - 1)
                except Exception:
                    self.stats.errors += 1
                    continue
                if not found:
                    continue
                fn = call.child_by_field_name("function")
                done: set[str] = set()
                for site, hops in sorted(found, key=lambda x: x[1]):
                    if site.sql in done or len(done) >= O.LOOP_STATEMENTS:
                        continue
                    done.add(site.sql)
                    orm = site.orm or {}
                    note = (f"N+1: this call runs once per iteration of the loop at line {loop.start_point[0] + 1}; the statement is in "
                            f"{site.symbol or site.file} ({site.file}:{site.line})" + (f", {hops} call(s) further down" if hops else ""))
                    st = Stmt(site.sql, orm.get("operation", "select"), orm.get("model_or_table", ""), "medium" if hops == 0 else "low",
                              [note], site.engine_hint)
                    self.emit(gf, call, [st], orm.get("library", ""), trim(_txt(fn) if fn is not None else "", 80), in_loop=True,
                              loop_copy=True)
                    if not gf.test:
                        self.stats.loop_sites += 1


LAST: dict = {"summary": {}, "tables": [], "untranslated": [], "replaced": []}


def apply_settings(settings: dict | None) -> None:
    settings = settings or {}
    O.MARKER_CHARS = int(settings.get("orm_marker_chars", O.DEFAULT_MARKER_CHARS))
    O.WRAPPER_ROUNDS = int(settings.get("orm_wrapper_rounds", O.DEFAULT_WRAPPER_ROUNDS))
    O.LOOP_HOPS = int(settings.get("orm_loop_hops", O.DEFAULT_LOOP_HOPS))
    O.LOOP_STATEMENTS = int(settings.get("orm_loop_statements", O.DEFAULT_LOOP_STATEMENTS))
    O.IN_TESTS = bool(settings.get("orm_in_tests", False))
    T.DEPTH = int(settings.get("orm_depth", T.DEFAULT_DEPTH))


def extract(ctx, existing: list[RawSite]) -> list[RawSite]:
    """ORM and builder sites of the parsed Go files, added to the Go extractor's own sites. An existing
    site that only said "the SQL is in a variable" is dropped where the builder behind that variable is now
    written out (`sql, args, _ := query.ToSql()` then `db.Select(&rows, sql, args...)`)."""
    LAST["summary"], LAST["tables"], LAST["untranslated"], LAST["replaced"] = {}, [], [], []
    types = Types(ctx)
    from . import go_local_builder
    local = go_local_builder.extract(ctx, types)
    if local:
        # A second statement can share a line. Replace only the driver call that
        # the raw extractor could not follow through the builder.
        replaced = {(s.file, s.line, s.sink) for s in local}
        existing = [s for s in existing if s.sql or (s.file, s.line, s.sink) not in replaced] + local
    if not types.libs:
        return existing
    held_globals = set(ctx.used_globals)
    run = Run(ctx, types)
    for gf in run.files():
        for call in gf.calls:
            try:
                run.visit(gf, call)
            except Exception:      # one odd call must not stop the inventory
                run.stats.errors += 1
    run.instantiate()
    try:
        run.loop_sites()
    except Exception:
        run.stats.errors += 1
    ctx.used_globals.clear()
    ctx.used_globals.update(held_globals)

    dropped = 0
    kept: list[RawSite] = []
    LAST["replaced"] = []
    for s in existing:
        key = (s.file, s.symbol, s.expr.strip())
        if s.sql is None and key in run.replaced:
            dropped += 1
            new = run.replaced_by.get(key)
            if new is not None:
                # kept in the list as a ghost: discover gives it the id it had and passes that id to `new`
                LAST["replaced"].append((s, new))
                kept.append(s)
            continue
        kept.append(s)

    st = run.stats
    libs = sorted(set(st.seen) | set(st.seen_tests) | set(st.emitted) | set(st.raw))
    summary = {}
    for lib in libs:
        summary[lib] = {
            "calls_seen": st.seen[lib], "calls_seen_in_tests": st.seen_tests[lib], "calls_translated": st.emitted[lib],
            "sites_emitted": st.statements[lib], "calls_not_translated": st.seen[lib] - st.emitted[lib],
            "reasons": dict(st.reasons[lib].most_common()),
            "raw_sql_calls": st.raw[lib],        # Exec/Query/Raw with a SQL string: reported by the string extractor
        }
    LAST["summary"] = {
        "orm_calls": {lib: st.seen[lib] for lib in libs if st.seen[lib]},
        "orm_calls_in_tests": {lib: st.seen_tests[lib] for lib in libs if st.seen_tests[lib]},
        "orm": summary,
        "orm_go": {"test_files_translated": O.IN_TESTS, "wrappers": run.wrappers_found, "wrapper_calls": st.wrapper_calls, "loop_sites": st.loop_sites,
                   "unresolved_sites_replaced": dropped, "errors": st.errors,
                   "xorm_mapper": ("gonic" if types.xorm_gonic else "snake") if "xorm" in types.libs else ""},
    }
    LAST["untranslated"] = st.untranslated
    LAST["tables"] = model_tables(types)
    return kept + run.sites


def summary_extras() -> dict:
    return dict(LAST["summary"])


def model_tables(types: Types) -> list:
    """Tables the project declares as Go structs (tagged for xorm or GORM, or used in a statement)."""
    seen: dict[tuple[str, str], Model] = {}
    for m in types.tagged_models():
        seen[(m.dir, m.name)] = m
    for m in types._model_cache.values():
        if m is not None and m.used and m.cols:
            seen.setdefault((m.dir, m.name), m)
    out = []
    for m in seen.values():
        if not re.fullmatch(r"[A-Za-z_][\w.]*", m.table):
            continue
        out.append(GoTable(name=m.table, defined_at=[m.defined_at], primary_key=", ".join(m.pk),
                           columns=[_column(c) for c in m.cols], indexes=list(m.indexes)))
    return out


def _column(c) -> dict:
    """A model column with an SQL type; the Go type it came from is kept beside it, and an unknown one is said."""
    from .orm_go_types import go_column_type
    sql, known = go_column_type(c.under or c.type)
    if c.pk and sql == "bigint" and sql != c.type:
        sql = "integer"             # SQLite's rowid key, as the ORMs build an integer primary key there
    out = {"name": c.name, "type": sql}
    if sql != c.type:
        out["go_type"] = c.type
    if not known:
        out["note"] = f"Go type {c.type} has no SQL type CodeCop knows: built as text"
    return out


def _table_base():
    from .schema import Table
    return Table


@dataclass
class GoTable(_table_base()):
    indexes: list[dict] = field(default_factory=list)


def tables() -> list:
    return list(LAST["tables"])
