"""Trace repository-defined, fluent Go SQL builders to calls that actually execute them.

Identify the builder by its declaration, SQL renderer and driver calls, independent of
package name. Reuse the existing Squirrel expression evaluator for the shared fluent
operations. Application wrappers are followed with concrete arguments and the
caller's repository type. A builder that is merely constructed is not a query.
"""
from __future__ import annotations

import re
from collections import defaultdict

from .base import trim
from .go import (FUNC_DECL, STRING_TYPES, _txt, _walk, bare_type, call_args, callee_name,
                 decode_string, param_names, param_type, recv_type)
from .orm_go import Cond, Env, Q, Stmt, marker, render
from .orm_go_run import Run
from .orm_go_types import TypeRef

DRIVERS = {"Exec", "ExecContext", "Query", "QueryContext", "QueryRow", "QueryRowContext"}
EMPTY_VARIADIC = object()
MAX_HOPS = 5
MAX_VISITS = 128


def _concrete(gf, node):
    if node.type in STRING_TYPES:
        return decode_string(node)
    if node.type == "identifier" and not gf._local(_txt(node), node):
        res = gf.resolve(node, node, 0)
        if res is not None and not res.dynamic:
            return res.text
    return None


def _fields(types, dirs):
    """Unique string fields initialized in struct literals, including embedded constructor calls.

    For Repo{newBase(db, "items")}, follow newBase's return Base{table: name}.
    Multiple or dynamic constructor values keep the receiver field unresolved.
    """
    values = defaultdict(set)
    for directory in dirs:
        for gf in types.ctx.dir_files[directory]:
            if gf.test:
                continue
            for lit in _walk(gf.root):
                if lit.type != "composite_literal":
                    continue
                typ, body = lit.child_by_field_name("type"), lit.child_by_field_name("body")
                if not body or not typ or typ.type != "type_identifier":
                    continue
                owner = _txt(typ)
                fields = types.fields(TypeRef(owner, gf))
                for i, el in enumerate(c for c in body.named_children if c.type != "comment"):
                    if el.type == "keyed_element":
                        key = el.child_by_field_name("key")
                        value = el.child_by_field_name("value")
                        if not key or not value or not value.named_children:
                            continue
                        field, arg = _txt(key), value.named_children[0]
                    elif el.named_children and i < len(fields):
                        field, arg = fields[i][0], el.named_children[0]
                    else:
                        continue
                    if field:
                        values[directory, owner, field].add(_concrete(gf, arg))
                    if arg.type != "call_expression":
                        continue
                    hit = types.callee(gf, arg)
                    if hit is None or hit[1].type != "function_declaration":
                        continue
                    cgf, func = hit
                    result = types.result_type(cgf, func)
                    if not result or not any(not name and bare_type(t) == bare_type(result.text)
                                             for name, t, *_ in fields):
                        continue
                    params = dict(zip(param_names(func), call_args(arg)))
                    for k in _walk(func, ("func_literal",)):
                        if k.type != "keyed_element" or cgf._literal_type(k) != bare_type(result.text):
                            continue
                        key, val = k.child_by_field_name("key"), k.child_by_field_name("value")
                        if key and val and _txt(val) in params:
                            values[directory, owner, _txt(key)].add(_concrete(gf, params[_txt(val)]))
    return {key: next(iter(v)) for key, v in values.items() if len(v) == 1 and None not in v}


def _builders(types):
    """Builder package -> constructor name -> receiver type. Require a real SQL renderer."""
    out = {}
    for directory, funcs in types.funcs.items():
        methods = types.methods.get(directory, {})
        names = {}
        for name in ("Select", "Insert", "Update", "Delete"):
            if name not in funcs:
                continue
            gf, fn = funcs[name]
            result = types.result_type(gf, fn)
            if not result or gf.test:
                continue
            typ = bare_type(result.text)
            renderer = methods.get((typ, "ToSQL")) or methods.get((typ, "ToSql"))
            if renderer and re.search(rf"\b{name.upper()}\b", _txt(renderer[1])):
                names[name] = typ
        if "Select" in names and all((names["Select"], op) in methods for op in ("From", "Where")):
            out[directory] = names
    return out


class LocalRun(Run):
    def __init__(self, ctx, types, packages):
        super().__init__(ctx, types)
        self.packages = packages
        self.imports = {}
        for gf in ctx.files.values():
            if gf.test:
                continue
            for alias, path in gf.imports.items():
                directory = ctx.import_dir(gf.dir, path)
                if directory in packages and alias != "_":
                    self.imports[gf.rel, alias] = directory
        self.dirs = {ctx.files[f].dir for f, _ in self.imports} | set(packages)
        self.constants = _fields(types, self.dirs)
        self.owner = None
        self.read_params = set()
        self.visits = 0
        self.sinks = self._sinks()
        self.wrapper_names = set()
        for directory in self.dirs:
            for gf, fn in [*types.funcs[directory].values(), *types.methods[directory].values()]:
                if any(self._builder_type(fn, p) for p in param_names(fn)):
                    self.wrapper_names.add(_txt(fn.child_by_field_name("name")))

    def _builder_type(self, fn, name):
        typ = bare_type(param_type(fn, name))
        return any(typ in self.types.decls[pkg] for pkg in self.packages)

    def _sinks(self):
        """Mark only terminals that reach a driver via calls within the builder package."""
        result = set()
        for directory in self.packages:
            edges = defaultdict(set)
            for gf, fn in [*self.types.funcs[directory].values(), *self.types.methods[directory].values()]:
                for c in self.calls_in(gf, fn):
                    name, recv, _ = callee_name(c.child_by_field_name("function"))
                    if recv is not None and name in DRIVERS:
                        result.add(fn.id)
                    elif recv is None and name in self.types.funcs[directory]:
                        edges[fn.id].add(self.types.funcs[directory][name][1].id)
            for _ in range(6):
                result.update(key for key, children in edges.items() if children & result)
        return result

    def package(self, gf, recv, name):
        if recv is None:
            if name in self.types.funcs[gf.dir] or name in self.types.decls[gf.dir]:
                return gf.dir if gf.dir in self.packages else None
            return self.imports.get((gf.rel, "."))
        if recv.type in ("identifier", "package_identifier") and gf._local(_txt(recv), recv) is None:
            return self.imports.get((gf.rel, _txt(recv)))
        return None

    def text(self, gf, node, at, env=None, depth=0):
        if node is not None and node.type == "selector_expression" and self.owner:
            obj = node.child_by_field_name("operand")
            fn = gf._enclosing(node, FUNC_DECL)
            if obj and fn and obj.type == "identifier":
                local = gf._local(_txt(obj), node)
                receiver = fn.child_by_field_name("receiver")
                if receiver and local and local[1].node == fn and any(
                        _txt(c) == _txt(obj) for p in receiver.named_children for c in p.children_by_field_name("name")):
                    key = (*self.owner, _txt(node.child_by_field_name("field")))
                    return self.constants.get(key) or marker(_txt(node))
        if node is not None and node.type == "binary_expression" and _txt(node.child_by_field_name("operator")) == "+":
            return "".join(self.text(gf, node.child_by_field_name(side), at, env, depth + 1) for side in ("left", "right"))
        return super().text(gf, node, at, env, depth)

    def _ident(self, gf, node, at, env, depth):
        if env and _txt(node) in env.params:
            local = gf._local(_txt(node), at)
            if local and local[1].kind == "param":
                self.read_params.add(id(env.params))
        return super()._ident(gf, node, at, env, depth)

    def _literal(self, gf, node, at, env, depth):
        typ = node.child_by_field_name("type")
        if typ is None:
            return None
        name = _txt(typ).split(".")[-1]
        pkg = self.package(gf, typ.child_by_field_name("package"), name)
        if pkg is not None and name in self.types.decls[pkg]:
            return self._condition(gf, node, at, env, depth, "squirrel", name)
        return None

    def _call(self, gf, node, at, env, depth):
        name, recv, _ = callee_name(node.child_by_field_name("function"))
        pkg = self.package(gf, recv, name)
        if pkg is not None and (name in self.packages[pkg] or name == "Expr"):
            v = self._lib_func("squirrel", name, call_args(node), node, gf, at, env, depth)
            if isinstance(v, Q):
                v.flags.add("local:" + pkg)
            return v
        return super()._call(gf, node, at, env, depth)

    def _user_call(self, gf, node, at, env, depth):
        hit = self.types.callee(gf, node, at)
        if not hit or hit[0].dir not in self.dirs:
            return None
        cgf, fn = hit
        result = self.types.result_type(cgf, fn)
        if not result or not any(bare_type(result.text) in names.values() for names in self.packages.values()):
            return None
        binds = self.bindings(gf, node, env, fn, depth)
        return self._inline(cgf, fn, binds, depth)

    def bindings(self, gf, call, env, fn, depth):
        values = {}
        for name, arg in zip(param_names(fn), call_args(call)):
            if self._builder_type(fn, name):
                value = self.eval(gf, arg, call, env, depth + 1)
                if isinstance(value, (Q, Cond)):
                    values[name] = value
        # Carry absence through forwarding calls, e.g. load(q) -> filter(q, opts...).
        # A nonempty-option guard cannot run when no variadic arguments were supplied.
        params, args = param_names(fn), call_args(call)
        if params and param_type(fn, params[-1]).startswith("..."):
            empty = env and env.params.get(EMPTY_VARIADIC)
            if len(args) == len(params) - 1 or (len(args) == len(params) and empty and _txt(args[-1]) == empty + "..."):
                values[EMPTY_VARIADIC] = params[-1]
        return values

    def _assign(self, gf, name, state, e, cond, env, depth):
        empty = env and env.params.get(EMPTY_VARIADIC)
        if cond and empty:
            branch = gf._enclosing(e.node, ("if_statement",))
            if branch and not branch.child_by_field_name("alternative"):
                test = branch.child_by_field_name("condition")
                if test and re.fullmatch(r"len\(" + re.escape(empty) + r"\)\s*>\s*0(?:\s*&&[^|]*)?", _txt(test)):
                    return state
        return super()._assign(gf, name, state, e, cond, env, depth)

    def _rendered(self, gf, call, name, env):
        """A direct driver call using the first result of builder.ToSQL()."""
        args = call_args(call)
        index = int(name.endswith("Context"))
        if len(args) <= index:
            return
        value = args[index]
        if value.type == "identifier":
            local = gf._local(_txt(value), call)
            if not local or local[1].index > 0 or local[2]:
                return
            value = local[1].value
        if value is None or value.type != "call_expression":
            return
        op, recv, _ = callee_name(value.child_by_field_name("function"))
        if op in ("ToSQL", "ToSql") and recv is not None:
            q = self.eval(gf, recv, value, env)
            if isinstance(q, Q) and any(flag.startswith("local:") for flag in q.flags):
                yield q

    def trace(self, gf, call, env=None, path=()):
        self.visits += 1
        if self.visits > MAX_VISITS:
            return
        name, recv, _ = callee_name(call.child_by_field_name("function"))
        pkg = self.package(gf, recv, name)
        if pkg is not None:
            target = self.types.funcs[pkg].get(name)
            if target and target[1].id in self.sinks:
                yield from (v for v in self.bindings(gf, call, env, target[1], 0).values() if isinstance(v, Q))
            return
        if recv is not None and name in DRIVERS:
            yield from self._rendered(gf, call, name, env)
        if recv is not None and name in self.terminal_names:
            q = self.eval(gf, recv, call, env)
            if isinstance(q, Q):
                for directory, names in self.packages.items():
                    target = self.types.methods[directory].get((names.get(q.kind.title()), name))
                    if target and target[1].id in self.sinks and "local:" + directory in q.flags:
                        yield q
                return
        if name not in self.wrapper_names or len(path) >= MAX_HOPS:
            return
        target = self.types.callee(gf, call)
        if not target or target[0].dir not in self.dirs or target[1].id in path:
            return
        cgf, fn = target
        binds = self.bindings(gf, call, env, fn, 0)
        if not any(isinstance(v, (Q, Cond)) for v in binds.values()):
            return
        for inner in self.calls_in(cgf, fn):
            # A wrapper may execute an unrelated query too. Propagate only the
            # statements that actually read a parameter supplied by this caller.
            self.read_params.discard(id(binds))
            for query in self.trace(cgf, inner, Env(params=binds), path + (fn.id,)):
                if id(binds) in self.read_params:
                    yield query

    def scan(self):
        self.terminal_names = {name for pkg in self.packages for (_, name), (_, fn) in self.types.methods[pkg].items()
                               if fn.id in self.sinks}
        names = DRIVERS | self.terminal_names | self.wrapper_names | {
            name for pkg in self.packages for name, (_, fn) in self.types.funcs[pkg].items() if fn.id in self.sinks}
        for gf in self.ctx.files.values():
            if gf.test or gf.dir not in self.dirs:
                continue
            for call in gf.calls:
                name, _, _ = callee_name(call.child_by_field_name("function"))
                if name not in names:
                    continue
                fn = gf._enclosing(call, FUNC_DECL)
                self.owner = (gf.dir, recv_type(fn)) if fn else None
                sink = trim(_txt(call.child_by_field_name("function")).split("[")[0], 80)
                self._inline_memo.clear()
                self.read_params.clear()
                self.visits = 0
                try:
                    seen = set()
                    for q in self.trace(gf, call):
                        sql = render(q)
                        if not sql or sql in seen or "«" in q.table or q.notes or (q.kind == "select" and not q.cols):
                            continue
                        seen.add(sql)
                        self.emit(gf, call, [Stmt(sql, q.kind, q.table.split()[0], "medium",
                                                  ["local fluent builder traced to a database call"], q.engine)],
                                  "local_builder", sink)
                except (ValueError, AttributeError, RecursionError, IndexError, TypeError):
                    self.stats.errors += 1
        return self.sites


def extract(ctx, types):
    packages = _builders(types)
    return LocalRun(ctx, types, packages).scan() if packages else []
