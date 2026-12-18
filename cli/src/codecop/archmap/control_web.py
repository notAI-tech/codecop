"""Literal environment reads and JS feature registries, without executing source."""
import re
from pathlib import Path

from .slice import LANG_OF, parser

_ENV = re.compile(r"[A-Za-z_][A-Za-z_0-9]{0,127}")
_FLAG = re.compile(r"[A-Za-z_][A-Za-z_0-9.-]{0,127}")
_READ = {"std::env::var", "env::var", "std::env::var_os", "env::var_os", "optional_trimmed_env"}
_DEFAULT = {"parse_env_bool", "parse_env_number", "parse_env_nonnegative_number", "nonempty_env_or_default"}


def _text(node):
    return node.text.decode("utf8") if node is not None else ""


def _literal(node):
    if node is not None and node.type in {"string_literal", "string"} and not node.has_error:
        return _text(node)[1:-1]
    return ""


def _default(node, key, opaque):
    if node is None:
        return "unknown"
    if node.type in {"string", "string_literal", "raw_string_literal"}:
        return opaque(_text(node) if node.type == "raw_string_literal" else _literal(node))
    value = _text(node)
    if value in ("true", "false"):
        return "on" if value == "true" else "off"
    if node.type in {"integer_literal", "float_literal", "number"}:
        if re.search(r"secret|token|pass|credential|private|key|pin|auth|salt|cert|cookie", key, re.I):
            return opaque(value)
        value = value.replace("_", "")
        if re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,6})?", value):
            return value
        return "custom"
    return "unknown"


def _args(call):
    args = call.child_by_field_name("arguments")
    return [n for n in args.named_children if not n.is_extra] if args else []


def _rust(node, constants, opaque):
    if node.type == "macro_invocation":
        name = _text(node.child_by_field_name("macro"))
        if name in {"env", "option_env"}:
            tokens = node.named_children[-1].named_children
            if tokens:
                yield _literal(tokens[0]), "required" if name == "env" else "unknown"
        return
    if node.type != "call_expression":
        return
    fn = node.child_by_field_name("function")
    if fn and fn.type == "generic_function":
        fn = fn.child_by_field_name("function")
    name = _text(fn)
    if name not in _READ and name not in _DEFAULT:
        return
    args = _args(node)
    if not args:
        return
    key = _literal(constants.get(_text(args[0]), args[0]))
    if name in _DEFAULT and len(args) == 2:
        yield key, _default(constants.get(_text(args[1]), args[1]), key, opaque)
        return
    default = "unknown"
    field = node.parent
    if field.type == "field_expression" and field.parent.type == "call_expression":
        method = _text(field.child_by_field_name("field"))
        fallbacks = _args(field.parent)
        if method in {"unwrap", "expect"}:
            default = "required"
        elif method in {"unwrap_or", "unwrap_or_else"} and fallbacks:
            value = fallbacks[0]
            if value.type == "closure_expression":
                value = value.child_by_field_name("body")
            if value and value.type == "call_expression":
                func = value.child_by_field_name("function")
                if func and _text(func.child_by_field_name("field")) in {"into", "to_string", "to_owned"}:
                    value = func.child_by_field_name("value")
            default = _default(constants.get(_text(value), value), key, opaque)
    yield key, default


def _web(node, opaque):
    if node.type == "variable_declarator" and _text(node.child_by_field_name("name")) == "FEATURE_FLAGS":
        obj = node.child_by_field_name("value")
        while obj and obj.type in {"as_expression", "satisfies_expression", "parenthesized_expression"}:
            obj = obj.named_children[0] if obj.named_children else None
        if obj and obj.type == "object":
            for pair in obj.named_children:
                if pair.type != "pair":
                    continue
                prop = pair.child_by_field_name("key")
                key = _literal(prop) or _text(prop)
                if _FLAG.fullmatch(key):
                    yield "flag", key, _default(pair.child_by_field_name("value"), key, opaque), pair.start_point.row + 1
    if node.type not in {"member_expression", "subscript_expression"}:
        return
    if _text(node.child_by_field_name("object")) not in {"process.env", "import.meta.env"}:
        return
    key = _text(node.child_by_field_name("property")) or _literal(node.child_by_field_name("index"))
    parent = node.parent
    if not _ENV.fullmatch(key) or (parent.type == "assignment_expression" and parent.child_by_field_name("left") == node):
        return
    if parent.type == "unary_expression" and _text(parent.child_by_field_name("operator")) == "delete":
        return
    default = "unknown"
    if (parent.type == "binary_expression" and parent.child_by_field_name("left") == node
            and _text(parent.child_by_field_name("operator")) in {"??", "||"}):
        default = _default(parent.child_by_field_name("right"), key, opaque)
    yield "env", key, default, node.start_point.row + 1


def extract(path: str, text: str, *, opaque=lambda value: "custom", strict=False) -> list[tuple[str, str, str, int]]:
    suffix = Path(path).suffix.lower()
    lang = "tsx" if suffix == ".cjs" else LANG_OF.get(suffix)
    if lang not in {"rust", "ts", "tsx"}:
        return []
    root = parser(lang).parse(text.encode()).root_node
    if strict and root.has_error:
        raise ValueError("Incomplete configuration syntax tree.")
    constants = {_text(n.child_by_field_name("name")): n.child_by_field_name("value")
                 for n in root.named_children if n.type == "const_item"}
    found = []
    stack = [root]
    while stack:
        node = stack.pop()
        if lang == "rust":
            if node.type == "mod_item" and _text(node.child_by_field_name("name")) == "tests":
                continue
            for key, default in _rust(node, constants, opaque):
                if _ENV.fullmatch(key):
                    found.append(("env", key, default, node.start_point.row + 1))
        else:
            found.extend(_web(node, opaque))
        stack.extend(reversed(node.named_children))
    return found
