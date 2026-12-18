"""Compare controlled React settings. Only names and source locations leave the parser."""
from collections import defaultdict
import re

from . import areas, slice as syntax


def _name(node):
    if node and node.type in {"identifier", "property_identifier", "member_expression"}:
        name = node.text.decode()
        if re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", name):
            return name
    return ""


def _positive(node):
    """A plain term in an OR is sufficient to disable the control. An AND is not."""
    if node.type == "binary_expression" and node.child_by_field_name("operator").type == "||":
        yield from _positive(node.child_by_field_name("left"))
        yield from _positive(node.child_by_field_name("right"))
    elif _name(node):
        yield node


def _bindings(fn):
    aliases, conditions, tags = {}, set(), []
    for node in syntax._walk(fn.node):
        if node.type == "variable_declarator":
            value = node.child_by_field_name("value")
            if value and value.type == "member_expression":
                aliases[_name(node.child_by_field_name("name"))] = _name(value)
        elif node.type == "ternary_expression" and node.parent.type == "jsx_expression":
            attr = node.parent.parent
            if attr and attr.type == "jsx_attribute" and _name(attr.named_children[0]) == "description":
                conditions.add(_name(node.child_by_field_name("condition")))
        elif node.type in {"jsx_opening_element", "jsx_self_closing_element"}:
            tags.append(node)
    bindings, gates = defaultdict(dict), []
    for node in tags:
        tag = _name(node.child_by_field_name("name"))
        attrs = {}
        for attr in node.named_children:
            if attr.type == "jsx_attribute" and len(attr.named_children) == 2:
                key, expr = attr.named_children
                if expr.type == "jsx_expression" and len(expr.named_children) == 1:
                    attrs[_name(key)] = expr.named_children[0]
        if tag.endswith(("Switch", "Toggle", "Checkbox")) and "checked" in attrs:
            checked = _name(attrs["checked"])
            handler = attrs.get("onCheckedChange") or attrs.get("onChange")
            if checked and handler and handler.type in {"arrow_function", "identifier", "member_expression"}:
                bindings[aliases.get(checked, checked)]["switch"] = attrs["checked"].start_point.row + 1
        if "disabled" in attrs and tag.endswith(("Picker", "Select", "Input")):
            kind = next(k for k in ("Picker", "Select", "Input") if tag.endswith(k))
            gates.extend((term, kind.lower()) for term in _positive(attrs["disabled"]))
    # Match after collecting all switches. Reordering the picker must not change the rule.
    for term, kind in gates:
        name = _name(term)
        key = aliases.get(name, name)
        if name in conditions or key in bindings:
            bindings[key][kind] = term.start_point.row + 1
    return bindings


def settings(functions):
    result = {}
    for fn in functions:
        if fn.lang != "tsx" or not fn.name[:1].isupper():
            continue
        if fn.node.has_error:
            return None
        for name, props in _bindings(fn).items():
            field = areas._words(name.split(".")[-1]).removesuffix(" enabled")
            if not field:
                continue
            effects = []
            if "switch" in props:
                effects.append("A switch controls " + field + ".")
            for kind in sorted(props.keys() - {"switch"}):
                effects.append(f"Turning on {field} disables the {kind}.")
            title = areas._words(re.sub(r"(?:Settings)?(?:Row|Panel|Form)$", "", fn.name)).capitalize()
            rule = f"{title} · {field}" if title else field.capitalize()
            result[fn.qual, name] = (rule, " ".join(effects), list(props.values()))
    return result
