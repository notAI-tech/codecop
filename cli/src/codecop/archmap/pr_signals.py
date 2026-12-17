"""Small static differences. Emit only vocabulary from the parser, never raw code."""
from pathlib import Path
import re

from . import change, slice as syntax


def _sql(text):
    import sqlglot
    from sqlglot import exp
    try:
        stmt = sqlglot.parse_one(text)
    except (sqlglot.errors.SqlglotError, ValueError, RecursionError):
        return {}
    if not isinstance(stmt, exp.Select):
        return {}
    result = {}
    for node in stmt.walk():
        if isinstance(node, (exp.Sum, exp.Count, exp.Avg, exp.Min, exp.Max)):
            line = node.meta.get("line")
            if line:
                name = node.key.upper() + (" DISTINCT" if isinstance(node.this, exp.Distinct) else "")
                result.setdefault(line, []).append(name)
        if isinstance(node, exp.Limit) and isinstance(node.expression, exp.Literal):
            value = node.expression.this
            line = node.expression.meta.get("line")
            if line and re.fullmatch(r"[0-9]{1,8}", value):
                result.setdefault(line, []).append("LIMIT " + value)
    return result


def _operations(path, lines):
    ext = Path(path).suffix
    if ext == ".sql":
        return _sql("\n".join(lines))
    lang = syntax.LANG_OF.get(ext)
    if not lang:
        return {}
    result = {}
    tree = syntax.parser(lang).parse("\n".join(lines).encode())
    for node in syntax._walk(tree.root_node):
        if node.type not in ("binary_expression", "binary_operator") or node.has_error:
            continue
        op = node.child_by_field_name("operator")
        if op and op.type in ("+", "-", "*", "/", "%", "//", "**", ">", "<", ">=", "<="):
            result.setdefault(op.start_point.row + 1, []).append(op.type)
    return result


def differences(root, base, head, hunks, texts):
    """Pair only one-line replacements in a single file, without charging a model call."""
    result = []
    cache = {}
    for h in hunks:
        path = h["file"]
        if (h["old_file"] != h["new_file"] or change.kind_of(path) != "code"
                or len(h["minus"]) != 1 or len(h["plus"]) != 1):
            continue
        if path not in cache:
            cache[path] = [_operations(path, change.lines_at(root, ref, path, texts) or []) for ref in (base, head)]
        a, b = h["old"][0], h["new"][0]
        old, new = cache[path][0].get(a), cache[path][1].get(b)
        if old and new and old != new:
            result.append(dict(file=path, before_line=a, after_line=b, before=" ".join(old), after=" ".join(new)))
    return result
