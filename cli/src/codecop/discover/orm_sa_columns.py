"""Resolve finite SQLAlchemy Core declaration sequences without loading the application."""

from __future__ import annotations

import ast

from .orm_py import Mod, Project, dotted


def _returned(fn: ast.FunctionDef):
    """A straight-line factory returning a sequence, possibly through a local variable."""
    bindings = {}
    for stmt in fn.body:
        if isinstance(stmt, ast.Return):
            return stmt.value, bindings
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            target = stmt.targets[0]
        elif isinstance(stmt, ast.AnnAssign):
            target = stmt.target
        elif isinstance(stmt, (ast.Assert, ast.Pass)) or (
            isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant)
        ):
            continue
        else:
            break
        if not isinstance(target, ast.Name) or target.id in bindings:
            break
        bindings[target.id] = stmt.value
    return None, {}


def expand_columns(project: Project, mod: Mod, args: list) -> list:
    """Follow *columns, *factory() and concatenations only when every item is known."""
    remaining = 512

    def sequence(m, node, local, depth):
        nonlocal remaining
        remaining -= 1
        if depth > 8 or remaining < 0:
            return None
        if isinstance(node, (ast.Tuple, ast.List)):
            items = []
            for item in node.elts:
                if isinstance(item, ast.Starred):
                    nested = sequence(m, item.value, local, depth + 1)
                    if nested is None:
                        return None
                    items.extend(nested)
                elif isinstance(item, ast.Call):
                    items.append(item)
                else:
                    return None
            return items
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left = sequence(m, node.left, local, depth + 1)
            right = sequence(m, node.right, local, depth + 1)
            return left + right if left is not None and right is not None else None
        if isinstance(node, ast.Name) and node.id in local:
            return sequence(m, local[node.id], local, depth + 1)
        call = isinstance(node, ast.Call)
        name = dotted(node.func if call else node)
        target = project.resolve(m, name) if name else None
        if target and call and target[0] == "func" and not node.args and not node.keywords:
            result, bindings = _returned(target[2])
            return sequence(target[1], result, bindings, depth + 1)
        if target and not call and target[0] == "value":
            return sequence(target[1], target[2], {}, depth + 1)
        return None

    out = []
    for arg in args:
        if isinstance(arg, ast.Starred):
            items = sequence(mod, arg.value, {}, 0)
            out.extend(items if items is not None else [arg])
        else:
            out.append(arg)
    return out


def column_factory(project: Project, mod: Mod, call: ast.Call) -> ast.Call | None:
    """Specialize a straight-line column factory using its actual literal arguments."""
    target = project.resolve(mod, dotted(call.func) or "")
    if not target or target[0] != "func" or any(isinstance(a, ast.Starred) for a in call.args):
        return None
    fn = target[2]
    result, local = _returned(fn)
    if local or not isinstance(result, ast.Call) or (dotted(result.func) or "").split(".")[-1] not in ("Column", "mapped_column"):
        return None
    params = [a.arg for a in (*fn.args.posonlyargs, *fn.args.args)]
    if len(call.args) > len(params) or any(k.arg is None for k in call.keywords):
        return None
    env = dict(zip(reversed(params), reversed(fn.args.defaults)))
    env.update({a.arg: value for a, value in zip(fn.args.kwonlyargs, fn.args.kw_defaults) if value is not None})
    env.update(zip(params, call.args))
    env.update({k.arg: k.value for k in call.keywords})

    def substitute(node):
        if isinstance(node, ast.Name) and node.id in env:
            return env[node.id]
        return node

    args = []
    for arg in result.args:
        if isinstance(arg, ast.Call) and (dotted(arg.func) or "").endswith("ForeignKey") and arg.args:
            ref = _reference(arg.args[0], substitute)
            if not ref:
                return None
            arg = ast.Call(func=arg.func, args=[ast.Constant(value=ref)], keywords=[])
        args.append(substitute(arg))
    keywords = [ast.keyword(arg=k.arg, value=substitute(k.value)) for k in result.keywords if k.arg]
    if fn.args.kwarg and any(k.arg is None and dotted(k.value) == fn.args.kwarg.arg for k in result.keywords):
        keywords.extend(k for k in call.keywords if k.arg not in params)
    return ast.Call(func=result.func, args=args, keywords=keywords)


def _reference(node, substitute):
    """Only literal names and simple interpolation, without executing arbitrary format expressions."""
    from string import Formatter
    from .orm_py import str_const

    if isinstance(node, ast.JoinedStr):
        parts = []
        for part in node.values:
            if isinstance(part, ast.FormattedValue):
                if part.conversion != -1 or part.format_spec is not None:
                    return None
                part = substitute(part.value)
            value = str_const(part)
            if value is None:
                return None
            parts.append(value)
        return "".join(parts)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format":
        template = str_const(node.func.value)
        if not template:
            return None
        values = {str(i): str_const(substitute(a)) for i, a in enumerate(node.args)}
        values.update({k.arg: str_const(substitute(k.value)) for k in node.keywords if k.arg})
        parts = []
        automatic = 0
        try:
            for text, field, spec, conversion in Formatter().parse(template):
                parts.append(text)
                if field is None:
                    continue
                if field == "":
                    field = str(automatic)
                    automatic += 1
                if spec or conversion or values.get(field) is None:
                    return None
                parts.append(values[field])
        except ValueError:
            return None
        return "".join(parts)
    return str_const(substitute(node))
