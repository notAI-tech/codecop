"""Recover the shape of parameter lists returned by Go helpers without running them."""

from __future__ import annotations

import re

from tree_sitter import Node

from .go import STRING_TYPES, GoFile, _txt, _walk, call_args, callee_name, param_names


def _compact(body: Node) -> str:
    """Drop comments and formatting, keeping literal contents intact."""
    return "".join(_txt(n) for n in _walk(body, stop=STRING_TYPES)
                   if n.type in STRING_TYPES or (not n.child_count and n.type not in ("comment", ";")))


def _numbered(owner: GoFile, name: str, depth: int = 0) -> bool:
    """A decimal PostgreSQL bind, possibly via a forwarding function."""
    hit = owner._find_fn(name, None)
    if not hit or depth > 2:
        return False
    owner, fn = hit
    body = fn.child_by_field_name("body")
    names = param_names(fn)
    if body is None or len(names) != 1 or not names[0]:
        return False
    arg = re.escape(names[0])
    text = _compact(body)
    if text in (f'{{return"$"+fmt.Sprint({arg})}}', f'{{return"$"+strconv.Itoa({arg})}}',
                f'{{returnfmt.Sprintf("$%d",{arg})}}'):
        return True
    forward = re.fullmatch(r"{return(\w+)\(" + arg + r"\)}", text)
    return bool(forward and _numbered(owner, forward[1], depth + 1))


def joined_binds(file: GoFile, name: str, args: list[Node], at: Node, depth: int, text: str) -> str | None:
    """Recognize a loop joining binds. Keep the loop sample dynamic for IN,
    expand a numbered VALUES list only for a known literal or slice length."""
    hit = file._find_fn(name, None)
    if not hit or file._local(name, at):
        return None
    owner, fn = hit
    body = fn.child_by_field_name("body")
    if body is None:
        return None
    source = _compact(body)
    join = re.search(r'strings\.Join\((\w+),", *"\)', source)
    if not join or source.count("return") != 1:
        return None
    # Keep one representative run-time argument, inside the original parentheses.
    wrapped = text.startswith("(") and text.endswith(")")
    if wrapped:
        if 'return"("+' + join[0] + '+")"' not in source:
            return None
        if text == "(?)":
            return text
    match = re.fullmatch(r"«(\w+)\((\w+)\s*\+\s*(\w+)\)»", text[1:-1] if wrapped else text)
    if not match or not _numbered(owner, match[1]):
        return None
    if wrapped:
        return text
    names = param_names(fn)
    if len(names) != 1 or len(args) != 1 or match[3] != "1":
        return None
    # Only the exact 1..n append loop establishes the numbering and cardinality.
    var, index, bind = join[1], match[2], match[1]
    loop = (f"{{{var}:=[]string{{}}for{index}:=range{names[0]}{{"
            f"{var}=append({var},{bind}({index}+1))}}return{join[0]}}}")
    if source != loop:
        return None
    arg = args[0]
    if arg.type == "int_literal" and re.fullmatch(r"[1-9]\d{0,2}", _txt(arg)):
        count = int(_txt(arg))
    elif arg.type == "call_expression" and callee_name(arg.child_by_field_name("function"))[2] == "len":
        values = call_args(arg)
        items = file._list(values[0], at, depth + 1) if len(values) == 1 else None
        if not items or any("..." in it.text for it in items[0]):
            return None
        count = len(items[0])
    else:
        return None
    if 1 <= count <= 512:
        return ", ".join(f"${i}" for i in range(1, count + 1))
    return None
