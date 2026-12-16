"""Small traversals for the read-only Python discovery passes."""
from __future__ import annotations

import ast
from collections import deque


def statements(tree):
    """ast.walk order, skipping expressions. Only statement suites can contain imports or definitions."""
    queue = deque([tree])
    while queue:
        node = queue.popleft()
        yield node
        # Preserve field order (notably try/except/else/finally). Match cases and
        # exception handlers are an extra level, just as in ast.walk.
        for field in node._fields:
            if field in ("body", "handlers", "orelse", "finalbody", "cases"):
                suite = getattr(node, field, None)
                if isinstance(suite, list):
                    queue.extend(suite)


def parents(tree):
    """Breadth-first child -> parent map. Iterating its keys visits calls in ast.walk order."""
    result = {}
    queue = deque([tree])
    while queue:
        node = queue.popleft()
        for child in ast.iter_child_nodes(node):
            result[child] = node
            if child._fields:
                queue.append(child)
    return result
