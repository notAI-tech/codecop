"""A representative cardinality for a variable-length list of SQL values.

Keep runtime identifiers, expressions and predicates opaque. Expand a recognised
generator only at its use in an IN list or a VALUES clause.
"""
from __future__ import annotations

import re

from .python import Res, _ph, _txt


def _stringified(pf, source):
    """A plain map(str, seq) or str(item) for item in seq. The schema must still prove a numeric target."""
    from .python import FUNC_TYPES
    fn = source.child_by_field_name("function")
    if fn and _txt(fn) == "map":
        args = source.child_by_field_name("arguments")
        if not args or args.named_child_count != 2 or _txt(args.named_children[0]) != "str":
            return False
        seq = args.named_children[1]
        builtins = ("map", "str")
    else:
        body = source.child_by_field_name("body")
        clauses = [c for c in source.named_children if c != body and c.type != "comment"]
        if not body or body.type != "call" or len(clauses) != 1 or clauses[0].type != "for_in_clause":
            return False
        target = clauses[0].child_by_field_name("left")
        if not target or target.type != "identifier" or _txt(target) == "str" or _txt(body) != f"str({_txt(target)})":
            return False
        seq = clauses[0].child_by_field_name("right")
        builtins = ("str",)
    if not seq or seq.type not in ("identifier", "attribute", "subscript"):
        return False
    func = pf._enclosing(source, FUNC_TYPES)
    return not any(name in pf.funcs or name in pf.module_assigns or name in pf.imports or
                   (func and (name in pf._scope_assigns(func) or pf._is_param(func, name))) for name in builtins)


def repeated(pf, separator, source, base):
    """A single bind multiplied by the length of a runtime sequence."""
    if not re.fullmatch(r"""(['"]), *\1""", _txt(separator)):
        return None
    if base.type == "string":
        token = re.fullmatch(r"""(['"])(\?)\1""", _txt(base))
    elif base.named_child_count == 1:
        token = re.fullmatch(r"""(['"])(\?|%s)\1""", _txt(base.named_children[0]))
    else:
        return None
    if not token:
        return None
    marker = _ph(source)
    pf._bind_lists[marker.text] = (token[2], False)
    return Res(marker.text, via_name=True)


def generated(pf, separator, source):
    """Read one unfiltered generator of values, ?, %s, or enumerate-indexed :name0 binds."""
    if not re.fullmatch(r"""(['"]), *\1""", _txt(separator)):
        return None
    if _stringified(pf, source):
        marker = _ph(source)
        pf._bind_lists[marker.text] = (None, False)
        return Res(marker.text, via_name=True)
    body = source.child_by_field_name("body")
    clauses = [c for c in source.named_children if c != body and c.type != "comment"]
    if not body or body.type != "string" or len(clauses) != 1 or clauses[0].type != "for_in_clause":
        return None
    clause = clauses[0]
    names, seq = clause.child_by_field_name("left"), clause.child_by_field_name("right")
    if not names or not seq:
        return None
    index = ""
    if seq.type == "call":
        fn, args = seq.child_by_field_name("function"), seq.child_by_field_name("arguments")
        if (not fn or _txt(fn) != "enumerate" or not args or args.named_child_count != 1
                or names.type != "pattern_list" or names.named_child_count != 2):
            return None
        index = _txt(names.named_children[0])
        seq = args.named_children[0]
    if seq.type not in ("identifier", "attribute"):
        return None
    match = re.fullmatch(r"""(f?)(['"])(\(?)(\?|%s|:[A-Za-z_]\w*\{\w+})(\)?)\2""", _txt(body))
    if not match or bool(match[3]) != bool(match[5]):
        return None
    bind = match[4]
    if bind.startswith(":") and (not match[1] or not index or not bind.endswith("{" + index + "}")):
        return None
    marker = _ph(source)
    pf._bind_lists[marker.text] = (match[3] + bind.split("{")[0] + match[5], bool(match[3]))
    # Keep this symbolic through .format() and assignments. Only the final SQL determines its use.
    return Res(marker.text, via_name=True)


def expand(sites, lists, size):
    if not lists or not (1 <= size <= 1000):
        return
    for site in sites:
        if not site.sql or "«" not in site.sql:
            continue
        for match in re.finditer(r"\b(IN\s*\(|VALUES\s+)\s*(«[^»]*»)", site.sql, re.I):
            marker = match[2]
            if marker not in lists or site.sql.count(marker) != 1:
                continue
            value, row = lists[marker]
            if row != match[1].upper().startswith("VALUES"):
                continue
            if not row and not site.sql[match.end():].lstrip().startswith(")"):
                continue
            if value is None:
                # A list of unquoted strings is not a bind. Keep a separate fingerprint
                # until the baseline has a definition for the compared column.
                site.sql = site.sql.replace(marker, "«joined-in-values»")
                site.resolution = "template"
                site.built = {"representative_value_count": size, "basis": "python_stringified_values"}
                break
            if (len(value) + 10) * size > 100_000:
                continue
            def render(i):
                if ":" not in value:
                    return value
                return value[:-1] + str(i) + ")" if row else value + str(i)
            site.sql = site.sql.replace(marker, ", ".join(render(i) for i in range(size)))
            site.resolution = "template"
            site.built = {"representative_bind_count": size, "basis": "python_placeholder_generator"}
            break


def prepared_text(pf, arg):
    """A single SQLAlchemy text assignment, optionally decorated with bind and result metadata."""
    from .python import FUNC_TYPES
    if arg.type != "identifier":
        return None
    func = pf._enclosing(arg, FUNC_TYPES)
    if not func:
        return None
    writes = pf._scope_assigns(func).get(_txt(arg), ())
    if len(writes) != 1 or writes[0].end_byte > arg.start_byte or writes[0].parent.parent != func.child_by_field_name("body"):
        return None
    node = writes[0].child_by_field_name("right")
    while node:
        if node.type == "parenthesized_expression" and node.named_children:
            node = node.named_children[0]
            continue
        if node.type != "call":
            return None
        fn = node.child_by_field_name("function")
        if not fn:
            return None
        if _txt(fn) in ("text", "sa.text", "sqlalchemy.text"):
            return node
        if fn.type != "attribute" or _txt(fn.child_by_field_name("attribute")) not in ("bindparams", "columns"):
            return None
        node = fn.child_by_field_name("object")
