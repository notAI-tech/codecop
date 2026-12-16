"""Locate the callable a package scenario must exercise on each invocation."""

from __future__ import annotations

import ast
import re
from pathlib import Path

from . import generalnode, workspaces

_NODE_FUNCTIONS = {"function_declaration", "generator_function_declaration", "method_definition",
                   "arrow_function", "function_expression", "generator_function"}


def _python(source: str, line: int) -> int:
    candidates = []
    for n in ast.walk(ast.parse(source)):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            start = min([n.lineno] + [d.lineno for d in n.decorator_list])
            if start <= line <= n.end_lineno:
                candidates.append(start)
    # Python co_firstlineno includes the first decorator.
    return max(candidates, default=0)


def _node(source: str, line: int) -> int:
    stack = [generalnode._tree(source)]
    candidates = []
    while stack:
        n = stack.pop()
        if not n.start_point[0] < line <= n.end_point[0] + 1:
            continue
        if n.type in _NODE_FUNCTIONS:
            candidates.append(n)
        stack.extend(n.named_children)
    if not candidates:
        return 0
    # Prefer the outer declaration over an inline callback on the same line.
    n = max(candidates, key=lambda item: (item.start_point[0], -item.start_byte))
    # V8 uses UTF-16 code units. A method may start at its name or argument
    # list, but the end of its body is stable for both JS and stripped TS.
    prefix = source.encode()[:n.end_byte].decode()
    return len(prefix.encode("utf-16-le")) // 2


def go_import(target: str, files: dict[str, str]) -> str:
    module_file, relative = workspaces.go_target(target, files)
    module = re.search(r'(?m)^module\s+"?([^"\s]+)', files[module_file])
    if not module:
        raise ValueError("Go module has no import path")
    return (Path(module[1]) / Path(relative).parent).as_posix()


def _go(source: str, line: int) -> int:
    from .kinds.regex.extract import parser
    for node in parser("go").parse(source.encode()).root_node.named_children:
        if node.type in ("function_declaration", "method_declaration") and node.start_point[0] < line <= node.end_point[0] + 1:
            body = node.child_by_field_name("body")
            if body:
                first = next((n for n in body.named_children if n.type != "comment"), body)
                return first.start_point[0] + 1
    return 0


def markers(lang: str, location: str, files: dict[str, str]) -> dict[str, int]:
    """Zero means a file-level call check. Never weaken a known target for the repair."""
    if lang not in ("node", "python", "go"):
        return {}
    try:
        line = int(location.rpartition(":")[2])
    except ValueError:
        line = 0
    locate = {"node": _node, "python": _python, "go": _go}[lang]
    out = {}
    for tag, source in files.items():
        marker = 0
        try:
            if tag == "after" and source != files["before"] and out["before"]:
                # A repair may add imports, shifting the declaration down.
                original = files["before"].splitlines()
                updated = source.splitlines()
                anchor = original[line - 1]
                if original.count(anchor) == updated.count(anchor) == 1:
                    line = updated.index(anchor) + 1
            marker = locate(source, line) if line > 0 else 0
        except (SyntaxError, ValueError, RecursionError, IndexError):
            pass
        out[tag] = marker or (-1 if out.get("before") else 0)
    return out
