"""Inspect a single TSX source file without executing the application.

Recognise literal metric collections in JSX and local query filters feeding
rendered lists. References stop at local bindings. No inferred server semantics.
"""
from __future__ import annotations

import re
from collections import deque

from .slice import _params, _walk, parser, uses


def _parents(node):
    while (node := node.parent) is not None:
        yield node


def _literal(node):
    if node and node.type in ("string", "template_string"):
        return node.text.decode()[1:-1]
    return ""


def _method(node, name):
    if node.type == "call_expression":
        fn = node.child_by_field_name("function")
        if fn and fn.type == "member_expression":
            prop = fn.child_by_field_name("property")
            if prop and prop.text == name:
                return fn.child_by_field_name("object")
    return None


def inspect_page(text: str, *, trace: bool = True, trace_label: str | None = None) -> list[dict]:
    """Return metrics then filters with 1-based lines, preserving the same indices.

    Set trace=False for a light index. trace_label limits dependency walks to
    that literal label and its direct children, including repeated labels.
    """
    src = text.encode()
    root = parser("tsx").parse(src).root_node
    scopes = {}
    metrics, lists, filters = [], [], []
    labels = {}
    for node in _walk(root):
        if node.type == "variable_declarator":
            name = node.child_by_field_name("name")
            value = node.child_by_field_name("value")
            if not name or name.type != "identifier" or not value or value.has_error:
                continue
            scope = node.parent.parent
            scopes[scope, name.text.decode()] = value
            if _method(value, b"filter"):
                filters.append(value)
        elif node.type == "call_expression":
            target = _method(node, b"map")
            if target and target.type == "identifier":
                element = next((p for p in _parents(node) if p.type == "jsx_element"), None)
                tag = element and element.child_by_field_name("open_tag")
                name = tag and tag.child_by_field_name("name")
                if name:
                    lists.append((target, name.text.decode()))
        elif node.type == "object" and not node.has_error:
            fields = {pair.child_by_field_name("key").text.decode().strip("'\""): pair.child_by_field_name("value")
                      for pair in node.named_children if pair.type == "pair"}
            label, value = fields.get("label"), fields.get("value")
            if not label or label.type != "string" or not value or not _literal(label):
                continue
            tag = next((p for p in _parents(node) if p.type in ("jsx_opening_element", "jsx_self_closing_element")), None)
            name = tag and tag.child_by_field_name("name")
            if not name or not re.search(r"Metric|Stat(?:s|Card|Strip|Tile)|KPI|Kpi|Summary|Tile", name.text.decode()):
                continue
            labels[node] = _literal(label)
            parent = next((labels[p] for p in _parents(node) if p in labels), "")
            metrics.append((labels[node], value, parent, _literal(fields.get("caption"))))

    def resolve(expr, name):
        for scope in _parents(expr):
            if (scope, name) in scopes:
                return scopes[scope, name]
            if scope.type in ("function_declaration", "function_expression", "arrow_function") and name in _params(scope, src)[0]:
                break
        return None

    def dependencies(value, label, parent=""):
        if not trace or (trace_label is not None and trace_label not in (label, parent)):
            return {}
        # Breadth first so the nearest inputs appear before distant API calls.
        pending, found = deque([value]), {}
        while pending and len(found) < 32:
            expr = pending.popleft()
            for ref in uses(expr, src):
                name = ref.split(".")[0]
                dep = resolve(expr, name)
                if dep and dep != value and dep not in found and len(found) < 32:
                    found[dep] = name
                    pending.append(dep)
        return found

    def evidence(node):
        return {"expression": node.text.decode(), "line": node.start_point.row + 1}

    def item(kind, label, value, deps, parent="", caption="", used_by=None):
        return {"kind": kind, "label": label, "parent": parent, "caption": caption,
                "used_by": used_by or [], **evidence(value),
                "dependencies": [{"name": name, **evidence(dep)} for dep, name in deps.items()]}

    results = [item("metric", label, value, dependencies(value, label, parent), parent, caption)
               for label, value, parent, caption in metrics]
    for value in filters:
        consumers = [tag for target, tag in lists if resolve(target, target.text.decode()) == value]
        if not consumers:
            continue
        predicate = value.child_by_field_name("arguments")
        # Only query keys read by the predicate can identify this control.
        # Following the source of the collection can pick up unrelated filters.
        inputs = [resolve(predicate, ref.split(".")[0]) for ref in uses(predicate, src)]
        keys = set()
        for dep in [predicate, *inputs]:
            if dep:
                for call in _walk(dep):
                    if _method(call, b"get"):
                        args = call.child_by_field_name("arguments")
                        if args and args.named_child_count:
                            keys.add(_literal(args.named_children[0]))
        if len(keys) == 1 and "" not in keys:
            label = keys.pop().replace("_", " ").capitalize()
            results.append(item("filter", label, value, dependencies(value, label),
                                used_by=list(dict.fromkeys(consumers))))
    return results
