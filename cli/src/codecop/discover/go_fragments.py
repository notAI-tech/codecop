"""Static alternatives for pure Go helpers formatting numeric SQL fragments.

A guard comparing a parameter to a literal can only change its answer at that
literal. Test representatives of those intervals to find reachable returns,
but keep the caller's expressions in the SQL. Never run the application.
"""
from __future__ import annotations

import itertools
import math
import operator
import re

from tree_sitter import Node

from . import go

_COMPARE = {"==": operator.eq, "!=": operator.ne, ">": operator.gt, ">=": operator.ge,
            "<": operator.lt, "<=": operator.le}


def _condition(node: Node, env: dict[str, int]) -> bool:
    node = go._strip_parens(node)
    if node.type != "binary_expression":
        raise ValueError
    left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
    op = go._txt(node.child_by_field_name("operator"))
    if op in ("&&", "||"):
        a, b = _condition(left, env), _condition(right, env)
        return (a and b) if op == "&&" else (a or b)
    if op not in _COMPARE or left.type != "identifier" or right.type != "int_literal":
        raise ValueError
    return _COMPARE[op](env[go._txt(left)], int(go._txt(right)))


def _returned(node: Node, env: dict[str, int]) -> Node | None:
    if node.type in ("block", "statement_list"):
        for child in node.named_children:
            if child.type != "comment" and (result := _returned(child, env)) is not None:
                return result
        return None
    if node.type == "if_statement" and not node.child_by_field_name("initializer"):
        arm = "consequence" if _condition(node.child_by_field_name("condition"), env) else "alternative"
        branch = node.child_by_field_name(arm)
        return _returned(branch, env) if branch else None
    if node.type == "return_statement" and len(node.named_children) == 1:
        exprs = node.named_children[0].named_children
        if len(exprs) == 1:
            return exprs[0]
    raise ValueError


def _format(expr: Node, slots: dict[str, str]) -> str:
    if expr.type in go.STRING_TYPES:
        return go.decode_string(expr)
    if expr.type != "call_expression" or go.callee_name(expr.child_by_field_name("function"))[2] != "fmt.Sprintf":
        raise ValueError
    args = go.call_args(expr)
    if not args or args[0].type not in go.STRING_TYPES:
        raise ValueError
    values = [slots[go._txt(arg)] for arg in args[1:]]
    pieces = re.split(r"(%.)", go.decode_string(args[0]), flags=re.S)
    out = []
    for i, part in enumerate(pieces):
        if i % 2 == 0 and "%" not in part:
            out.append(part)
        elif part == "%%":
            out.append("%")
        elif part in ("%d", "%v") and values:
            out.append(values.pop(0))
        else:
            raise ValueError
    if values:
        raise ValueError
    return "".join(out)


def numeric_fragment(file: go.GoFile, call: Node, name: str, recv: Node | None, args: list[Node]) -> go.Res | None:
    """Only uniquely resolved package functions with integer inputs and no assignments or opaque branches."""
    if not args or len(args) > 4 or (recv is not None and recv.type != "identifier"):
        return None
    if file._local(go._txt(recv) if recv else name, call):
        return None
    hit = file._find_fn(name, recv)
    if not hit:
        return None
    owner, fn = hit
    result, body = fn.child_by_field_name("result"), fn.child_by_field_name("body")
    if (fn.type != "function_declaration" or fn.has_error or not body or body.end_byte - body.start_byte > 4096
            or not result or go._txt(result) != "string" or owner.imports.get("fmt") != "fmt"
            or "fmt.Sprintf" not in go._txt(body) or (owner.test and not file.test)):
        return None
    names = go.param_names(fn)
    if len(names) != len(args) or "fmt" in names or any(not n or n == "_" for n in names):
        return None
    # Include every boundary and one point either side, accounting for unsigned types.
    points = {0}
    for n in go._walk(body):
        if n.type == "int_literal":
            if not re.fullmatch(r"0|[1-9]\d{0,8}", go._txt(n)):
                return None
            v = int(go._txt(n))
            points.update((v - 1, v, v + 1))
    slots, choices = {}, {}
    for param, arg in zip(names, args):
        typ = re.fullmatch(r"(u?)int(8|16|32|64)?", go.param_type(fn, param))
        if not typ:
            return None
        value = go._txt(arg)
        if arg.type == "int_literal" and re.fullmatch(r"0|[1-9]\d{0,8}", value):
            slots[param] = value
            choices[value] = [int(value)]
        elif re.fullmatch(r"[a-zA-Z_]\w*(?:\.\w+)*", value):
            slots[param] = go._ph(arg).text
            bound = 1 << (int(typ[2] or 64) - (not typ[1]))
            choices[value] = sorted(p for p in points if (0 if typ[1] else -bound) <= p < bound)
        else:
            return None
    if math.prod(map(len, choices.values())) > 128:
        return None
    returns = {}
    try:
        for selection in itertools.product(*choices.values()):
            sample = dict(zip(choices, selection))
            expr = _returned(body, {p: sample[go._txt(a)] for p, a in zip(names, args)})
            if expr is None:
                return None
            if expr.start_byte not in returns:
                returns[expr.start_byte] = _format(expr, slots)
    except (KeyError, ValueError, RecursionError):
        return None
    alts = list(dict.fromkeys(returns[k] for k in sorted(returns)))
    if not alts or len(alts) > go.MAX_VARIANTS:
        return None
    if len(alts) == 1:
        return go.Res(alts[0], dynamic="«" in alts[0], via_name=True)
    return go.Res(go._ph(call).text, dynamic=True, via_name=True, alts=alts)


def joined(file: go.GoFile, source: Node, sep: go.Res, at: Node | None, depth: int) -> go.Res | None:
    """A slice built by appending in mutually exclusive arms cannot contain both sets of filters."""
    local = file._local(go._txt(source), at) if source.type == "identifier" and at else None
    arms = {}
    groups = {}
    if local:
        top, _, later = local
        for e in later:
            if e.kind == "assign" and (arm := file._arm(e.node, at, top)):
                arms[e.node.id] = arm
                groups.setdefault(arm[0], {})[arm[1]] = None
    groups = {k: v for k, v in groups.items() if len(v) > 1}
    if groups and math.prod(map(len, groups.values())) > go.MAX_VARIANTS:
        return None
    alts = {}
    for selection in itertools.product(*groups.values()):
        choice = dict(zip(groups, selection))
        skip = {eid for eid, (group, arm) in arms.items() if group in choice and choice[group] != arm}
        items = file._list(source, at, depth, skip=skip)
        if items is None:
            return None
        parts = []
        for i, item in enumerate(items[0]):
            if i:
                parts.append(sep)
            parts.append(item)
        value = go._join(parts)
        if not groups:
            return value.dyn() if items[1] else value
        alts.update(dict.fromkeys(value.alts or [value.text]))
        if len(alts) > go.MAX_VARIANTS:
            return None
    if len(alts) == 1:
        return go.Res(next(iter(alts)), dynamic=True)
    return go.Res(go._ph(source).text, dynamic=True, alts=list(alts))
