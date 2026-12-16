"""Review prompts for direct UI and HTTP message sinks. No execution or source text in the result.

Look at the value a changed call or alert actually presents. Do not infer what a helper,
translation key or variable will say, or treat an exception in a log as customer copy.
"""
from __future__ import annotations

from collections import Counter
from pathlib import Path
import re

from . import change, items

_UI = re.compile(r"(?:window\.)?alert|(?:toast|message|notification)\.(?:error|warn|warning)|show(?:Error|Warning)|set(?:Error|Warning)(?:Message)?")
_API = re.compile(r"(?:res|response|reply|c|ctx)(?:\.(?:status|code)\(\d+\))?\.(?:send|json)|(?:Next)?Response\.json|(?:Next)?Response")
_PY = re.compile(r"(?:(?:flask|web|responses|exceptions)\.)?(?:HTTPException|JSONResponse|JsonResponse|Response|jsonify|json_response|abort)")
_GENERIC = re.compile(r"(?:oops|error|warning|failed|failure|unknown error|unexpected error|internal (?:server )?error|"
                      r"server error|an (?:unexpected )?error (?:occurred|has occurred)|something went wrong|"
                      r"(?:operation|request) failed|please try again|try again)(?:[.!…] +(?:please )?try again(?: later)?)?[.!… ]*", re.I)
_ERR = r"(?:e|ex|exc|exception|err|error)"
_RAW = re.compile(rf"(?:str|repr|String)\(\s*{_ERR}\s*\)|{_ERR}\??\.(?:stack|message|stackTrace|toString\(\))|traceback\.format_exc\(\)")
_DIAGNOSTIC = re.compile(r"Traceback \(most recent call last\)|SQLSTATE(?:\[|:| )|\b(?:psycopg2?|sqlalchemy)\.(?:exc|errors?)\.")
_FIELDS = {"message", "error", "detail", "warning", "description", "stack", "traceback"}


def _issue(node):
    text = node.text.decode(errors="replace").strip()
    if _RAW.fullmatch(text):
        return "internal_detail"
    if node.type in ("string", "template_string", "jsx_text"):
        if _DIAGNOSTIC.search(text):
            return "internal_detail"
        if _GENERIC.fullmatch(text.strip("'\"` ")):
            return "generic_message"
        for part in node.named_children:
            if part.type in ("template_substitution", "interpolation") and part.named_children:
                value = part.named_children[0].text.decode(errors="replace").strip()
                if _RAW.fullmatch(value) or re.fullmatch(_ERR, value):
                    return "internal_detail"


def _fields(node):
    for pair in node.named_children:
        key, value = pair.child_by_field_name("key"), pair.child_by_field_name("value")
        if key and value:
            yield key.text.decode(errors="replace").strip("'\""), value


def _values(node):
    if node.type not in ("object", "dictionary"):
        yield node
        return
    for key, value in _fields(node):
        if key in _FIELDS:
            yield value


def _mapped_validation(call, parts, value):
    """A named validation failure intentionally translated to a client error."""
    if not re.fullmatch(rb"str\(\w+\)", value.text):
        return False
    if not (re.fullmatch(rb"4\d\d", parts[0].text) or
            any(re.fullmatch(rb"status_code\s*=\s*4\d\d", arg.text) for arg in parts)):
        return False
    block = call.parent.parent if call.parent else None
    if not block or block.type != "block" or block.parent.type != "except_clause":
        return False
    caught = block.parent.child_by_field_name("value")
    return caught and re.fullmatch(rb"(?:ValueError|InvalidInputError|ValidationError)\s+as\s+" +
                                   re.escape(value.text[4:-1]), caught.text)


def _socket_reply(node):
    """Nest emits event/data returns from subscribed methods to the client."""
    obj = node.named_children[0] if node.named_children else None
    if not obj or obj.type != "object":
        return
    fields = dict(_fields(obj))
    data = fields.get("data")
    if "event" not in fields or not data or data.type != "object":
        return
    parent = node.parent
    while parent and parent.type in ("statement_block", "catch_clause", "try_statement", "if_statement"):
        parent = parent.parent
    if not parent or parent.type != "method_definition":
        return
    decorator = parent.prev_named_sibling
    while decorator and decorator.type == "decorator":
        if decorator.text.startswith(b"@SubscribeMessage("):
            yield from _values(data)
            return
        decorator = decorator.prev_named_sibling


def _messages(node):
    if node.type == "return_statement":
        for value in _socket_reply(node):
            yield "socket", value
        return
    if node.type == "jsx_element":
        opening, *rest = node.named_children
        if len(rest) != 2 or not re.search(rb'^<(?:Alert|ErrorMessage|Warning)(?:\s|>)|\brole=["\']alert["\']', opening.text):
            return
        value = rest[0]
        if value.type == "jsx_expression" and value.named_children:
            value = value.named_children[0]
        yield "ui", value
        return
    fn = node.child_by_field_name("function") or node.child_by_field_name("constructor")
    args = node.child_by_field_name("arguments")
    if not fn or not args or fn.end_byte - fn.start_byte > 90:
        return
    name = re.sub(r"\s+", "", fn.text.decode(errors="replace"))
    parts = [a for a in args.named_children if a.type != "comment"]
    if not parts:
        return
    if node.type == "call":
        if not _PY.fullmatch(name):
            return
        for i, arg in enumerate(parts):
            if arg.type == "keyword_argument":
                if arg.child_by_field_name("name").text.decode(errors="replace") not in _FIELDS | {"content", "data"}:
                    continue
                arg = arg.child_by_field_name("value")
            elif i != int(name.split(".")[-1] in ("HTTPException", "abort")):
                continue
            for value in _values(arg):
                if not _mapped_validation(node, parts, value):
                    yield "api", value
    elif name in ("toaster.create", "toast") and parts[0].type == "object":
        fields = dict(_fields(parts[0]))
        level = fields.get("type") or fields.get("status")
        if level and level.text.strip(b"'\"") in (b"error", b"warning"):
            # A short title is fine if the description explains what happened.
            for key in ("title", "description"):
                value = fields.get(key)
                if value and not (key == "title" and "description" in fields and _issue(value) == "generic_message"):
                    yield "ui", value
    elif _UI.fullmatch(name) and (len(parts) == 1 or not name.startswith("set")):
        for value in _values(parts[0]):
            yield "ui", value
        if name.startswith("toast.") and len(parts) > 1 and parts[1].type == "object":
            description = dict(_fields(parts[1])).get("description")
            if description:
                yield "ui", description
    elif _API.fullmatch(name):
        # A domain exception mapped to a particular 4xx can be a deliberate public contract.
        # Still flag stack traces and generic copy, but leave the mapped message alone.
        client_error = re.search(r"\(4\d\d\)", name) or (
            len(parts) > 1 and re.search(rb"\b4\d\d\b", parts[1].text))
        for value in _values(parts[0]):
            if not client_error:
                value = _raw_fallback(value)
            if client_error and value.text.endswith(b".message"):
                continue
            yield "api", value


def _local_value(node, sink):
    """Resolve one nearby immutable binding within the same catch block."""
    # A setter can store pending state for a later, sanitized rendering.
    fn = sink.child_by_field_name("function")
    if fn and fn.text.startswith(b"set"):
        return node
    block = sink.parent
    if block and block.type == "expression_statement":
        block = block.parent
    if not block or block.type != "statement_block" or block.parent.type != "catch_clause":
        return node
    statement = sink if sink.parent == block else sink.parent
    prev = statement.prev_named_sibling
    while prev and statement.start_point.row - prev.start_point.row <= 6:
        if prev.type == "lexical_declaration" and prev.text.startswith(b"const "):
            for declaration in prev.named_children:
                name = declaration.child_by_field_name("name")
                if name and name.text == node.text:
                    return declaration.child_by_field_name("value") or node
        prev = prev.prev_named_sibling
    return node


def _mapped_ui(value):
    """A discriminated API error routed by its kind is an intentional mapping."""
    if not re.fullmatch(rb"\w+\.message", value.text):
        return False
    name = value.text.split(b".")[0]
    parent = value.parent
    while parent and parent.type in ("arguments", "call_expression", "expression_statement", "switch_case", "switch_body"):
        parent = parent.parent
    if not parent or parent.type != "switch_statement":
        return False
    subject = parent.child_by_field_name("value")
    return subject and subject.text.strip(b"() ") == name + b".kind"


def _raw_fallback(node):
    """A raw message anywhere in a short fallback chain can reach the user."""
    stack = [node]
    for _ in range(12):
        if not stack:
            break
        part = stack.pop()
        if part.type == "binary_expression":
            op = part.child_by_field_name("operator")
            if op and op.text in (b"||", b"??"):
                stack.extend(reversed(part.named_children))
        elif _RAW.fullmatch(part.text.decode(errors="replace")):
            return part
    return node


def _ui_value(node):
    if node.type == "binary_expression":
        return _raw_fallback(node)
    # A fallback for non-Errors does not hide the raw Error branch.
    if node.type == "ternary_expression":
        condition = node.child_by_field_name("condition")
        value = node.child_by_field_name("consequence")
        if condition and value:
            guard = re.fullmatch(rf"({_ERR})\s+instanceof\s+Error", condition.text.decode(errors="replace"))
            if guard and value.text.startswith(guard[1].encode() + b"."):
                return _ui_value(value) if value.type == "binary_expression" else value
    return node


def _find(data, ext, f, root):
    from tree_sitter import Parser
    from ..discover.base import walk_tree
    from ..discover.python import LANG
    from ..discover.typescript import LANG_TS, LANG_TSX
    lang = LANG if ext == ".py" else LANG_TS if ext == ".ts" else LANG_TSX
    tree = Parser(lang).parse(data)
    helpers = {}
    for node in walk_tree(tree.root_node):
        if node.type not in ("call", "call_expression", "new_expression", "jsx_element", "return_statement") or node.has_error:
            continue
        if node.end_byte - node.start_byte > 4096:
            continue
        for surface, value in _messages(node):
            if surface in ("ui", "socket"):
                value = _ui_value(value)
            line = value.start_point.row + 1
            if f.get("status") != "added" and not change.touched(f, line, value.end_point.row + 1):
                continue
            if surface == "ui" and _mapped_ui(value):
                continue
            issue = _issue(value)
            if surface == "ui" and value.type == "call_expression":
                from .message_helpers import forwards
                if forwards(root, f["path"], tree.root_node, value, helpers):
                    issue = "internal_detail"
            if surface in ("ui", "socket") and value.type == "identifier":
                if _issue(_ui_value(_local_value(value, node))) == "internal_detail":
                    issue = "internal_detail"
            if surface == "socket":
                surface = "api"
            if issue:
                yield surface, line, issue


def hints(root: Path, ch: dict) -> list[dict]:
    """A small number of actionable suggestions, with internal details first."""
    found = {}
    root = Path(root).resolve()
    for f in ch.get("files", []):
        rel = f["path"]
        path = root / rel
        ext = path.suffix.lower()
        if ext not in (".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx"):
            continue
        if Path(rel).is_absolute() or any(p.startswith(".env") or p == ".." for p in Path(rel).parts):
            continue
        if f.get("status") != "added" and not f.get("lines"):
            continue
        try:
            if path.resolve() != path or not path.is_file():
                continue
            if items.classify(root, f, {"max_file_bytes": 512_000})[0] not in ("source", "ui"):
                continue
            data = path.read_bytes()
        except (OSError, RuntimeError):
            continue
        old = None
        for surface, line, kind in _find(data, ext, f, root):
            # A pure deletion in change.read also marks the preceding source line.
            if ch.get("base") and f.get("status") != "added":
                if old is None:
                    old = Counter((change.base_text(root, ch, f) or "").splitlines())
                    current = data.decode(errors="replace").split("\n")
                    counts = Counter(line.rstrip("\r") for line in current)
                text = current[line - 1].rstrip("\r")
                if counts[text] <= old[text]:
                    continue
            label = "API response" if surface == "api" else "UI message"
            if kind == "internal_detail":
                what = f"{label} may expose raw diagnostic details."
                action = "Keep diagnostics in private logs. Explain what failed and give a safe next step."
            else:
                what = f"{label} gives a generic error or warning."
                action = "Name the failed action and explain what the user can do next."
            if surface == "api":
                action += " Keep error codes stable for callers."
            found.setdefault((rel, line, kind), dict(file=rel, line=line, kind=kind, what=what, do=action))
    ranked = sorted(found.values(), key=lambda h: h["kind"] != "internal_detail")
    shown = ranked[:5]
    # Keep the short review, but preserve repeated locations for the coding agent.
    groups = {(h["file"], h["kind"], h["what"]): h for h in shown}
    for hint in ranked[5:]:
        row = groups.get((hint["file"], hint["kind"], hint["what"]))
        if row is not None and len(row.get("also_lines", [])) < 20:
            row.setdefault("also_lines", []).append(hint["line"])
    return shown
