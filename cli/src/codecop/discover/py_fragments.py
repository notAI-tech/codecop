"""Reconstruct literal fragment lists up to their first SQL join."""
from __future__ import annotations

import re

from .python import FUNC_TYPES, Res, _txt, _walk


def is_join(node):
    fn = node.child_by_field_name("function") if node.type == "call" else None
    return fn and fn.type == "attribute" and _txt(fn.child_by_field_name("attribute")) == "join"


def fragments(pf, call, limit):
    """Return each supported branch, or nothing if the list escaped or a mutation is unknown."""
    fn, args = call.child_by_field_name("function"), call.child_by_field_name("arguments")
    sep = fn.child_by_field_name("object")
    if not sep or sep.type != "string" or not args:
        return None
    if args.type != "generator_expression" and args.named_child_count != 1:
        return None
    source = args if args.type == "generator_expression" else args.named_children[0]
    if source.type in ("generator_expression", "list_comprehension", "call"):
        from .py_binds import generated
        return generated(pf, sep, source)
    appends = []
    if source.type == "identifier":
        func = pf._enclosing(call, FUNC_TYPES)
        if not func or func.type != "function_definition":
            return None
        name = _txt(source)
        body = func.child_by_field_name("body")
        assignments = [a for a in pf._scope_assigns(func).get(name, ()) if a.end_byte <= call.start_byte]
        if len(assignments) != 1 or assignments[0].parent.parent != body:
            return None
        source = assignments[0].child_by_field_name("right")
        for node in _walk(body):
            if not (assignments[0].end_byte <= node.start_byte < call.start_byte):
                continue
            if node.type != "identifier" or _txt(node) != name:
                continue
            attr = node.parent
            if attr.type != "attribute" or _txt(attr) != f"{name}.append" or attr.parent.type != "call":
                return None
            append = attr.parent
            values = append.child_by_field_name("arguments")
            if not values or len(values.named_children) != 1 or append.parent.type != "expression_statement":
                return None
            block = append.parent.parent
            guard = None
            if block != body:
                branch = block.parent
                if (not branch or branch.type != "if_statement" or branch.parent != body
                        or branch.child_by_field_name("alternative") or branch.end_byte > call.start_byte):
                    return None
                test = branch.child_by_field_name("condition")
                if not test or test.type != "identifier":
                    return None
                guard = _txt(test)
            appends.append((values.named_children[0], guard))
    if source and source.type == "binary_operator":
        initial = _repeat(pf, source, limit, sep)
        if isinstance(initial, Res):
            return initial
        if not initial:
            return None
    elif source and source.type in ("list", "tuple"):
        initial = source.named_children
    else:
        return None
    parts = [(c, None) for c in initial if c.type != "comment"] + appends
    if not parts or any(node.type != "string" for node, _ in parts):
        return None
    # Plain strings only. Never evaluate interpolation, escapes outside the extractor, or iterable calls.
    if any(any(c.type == "interpolation" for c in node.children) for node in [sep, *(n for n, _ in parts)]):
        return None
    separator = pf._string(sep, None, 0).text
    guards = list(dict.fromkeys(g for _, g in parts if g))
    if (1 << len(guards)) > limit:
        return None
    values = [(pf._string(n, None, 0).text, (1 << guards.index(g)) if g else 0) for n, g in parts]
    if sum(len(v) + len(separator) for v, _ in values) * (1 << len(guards)) > 1_000_000:
        return None
    texts = list(dict.fromkeys(separator.join(v for v, bit in values if not bit or bit & mask)
                               for mask in range(1 << len(guards))))
    # Empty fragments are often guarded by conditions outside the join itself.
    if not all(texts):
        return None
    for node, _ in parts:
        pf._consume(node)
    return Res(texts[0], via_name=True, alts=texts if len(texts) > 1 else None)


def _repeat(pf, node, limit, sep):
    """['%s'] * len(FIXED_KEYS) has an exact bind count. len(values) at runtime does not."""
    op = node.child_by_field_name("operator")
    base, count = node.child_by_field_name("left"), node.child_by_field_name("right")
    if not op or _txt(op) != "*" or not base or not count or base.type not in ("tuple", "list", "string"):
        return None
    if count.type == "integer" and _txt(count).isdecimal() and len(_txt(count)) <= 5:
        n = int(_txt(count))
    else:
        fn, args = count.child_by_field_name("function"), count.child_by_field_name("arguments")
        if not fn or _txt(fn) != "len" or not args or args.named_child_count != 1:
            return None
        sequence = args.named_children[0]
        func = pf._enclosing(node, FUNC_TYPES)
        local = sequence.type == "identifier" and func and (
            pf._is_param(func, _txt(sequence)) or _txt(sequence) in pf._scope_assigns(func))
        if local or sequence.type in ("attribute", "subscript"):
            from .py_binds import repeated
            return repeated(pf, sep, node, base)
        if sequence.type == "identifier":
            name = _txt(sequence)
            seq = pf.module_assigns.get(name)
            if (not seq or seq.type != "tuple" or seq.parent.parent.parent != pf.root
                    or len(pf._scope_assigns(pf.root).get(name, ())) != 1):
                return None
            sequence = seq
        if sequence.type not in ("tuple", "list") or any(c.type == "list_splat" for c in sequence.named_children):
            return None
        n = sum(c.type != "comment" for c in sequence.named_children)
    if not 0 < n <= limit:
        return None
    if base.type == "string":
        return [base] * n if _txt(base) in ("'?'", '"?"') else None
    return [c for c in base.named_children if c.type != "comment"] * n


def percent(pf, base, right, at, depth):
    """Python performs this interpolation before the driver sees its %s placeholders."""
    from .python import _ph
    values = ([n for n in right.named_children if n.type != "comment"] if right.type == "tuple" else [right])
    args = iter(values)
    pieces = []
    start = 0
    expanded = len(base.text)
    for token in re.finditer(r"%%|%[sdr]", base.text):
        pieces.append(Res(base.text[start:token.start()]))
        start = token.end()
        if token[0] == "%%":
            pieces.append(Res("%"))
            continue
        arg = next(args, None)
        value = None
        if arg and token[0] == "%s" and (arg.type in ("identifier", "attribute", "string") or is_join(arg)):
            value = pf.resolve(arg, at, depth + 1)
        part = value or (_ph(arg) if arg else Res("«%»", True))
        expanded += len(part.text)
        if expanded > 1_000_000:
            return None
        pieces.append(part)
    if not pieces:
        return base
    pieces.append(Res(base.text[start:]))
    result = pf._join(pieces)
    result.dynamic |= base.dynamic
    result.via_name = True
    return result
