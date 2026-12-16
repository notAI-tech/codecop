"""Bounded pointers to existing tests that call the production symbol.

Only names and line numbers leave the parser. A spelling match can suggest a
setup to inspect, never prove identity, reachability or the expected result.
"""
from pathlib import Path
import re

from .archmap import slice as syntax
from .onboard_discovery import _read


def _language(path):
    ext = Path(path).suffix
    return "tsx" if ext == ".cjs" else syntax.LANG_OF.get(ext, "")


def _call(node):
    if node.type in syntax.CALL_TYPES:
        name, _ = syntax.call_parts(node)
        if name and name.end_byte - name.start_byte <= 80:
            return name.text.decode("utf8", "replace")
    return ""


def _test(node, lang):
    """Find a test, including anonymous JS callbacks and inline Rust tests."""
    owner = node.parent
    while owner:
        if owner.type in syntax.FUNC_TYPES:
            name = owner.child_by_field_name("name")
            label = name.text.decode("utf8", "replace") if name else ""
            if lang == "rust":
                prev = owner.prev_named_sibling
                while prev and prev.type == "attribute_item":
                    if b"test" in prev.text:
                        return owner
                    prev = prev.prev_named_sibling
            elif label.lower().startswith("test") or (lang == "java" and b"@Test" in owner.text[:256]):
                return owner
        if syntax.family(lang) == "ts" and _call(owner) in {"it", "test"}:
            return owner
        owner = owner.parent
    return None


def _assigned_method(source, lang, line):
    """Prefer a callable attached to an exported object over its private closures."""
    tree = syntax.parser(lang).parse(source)
    for node in syntax._walk(tree.root_node):
        if node.type != "assignment_expression" or not node.start_point[0] < line <= node.end_point[0] + 1:
            continue
        left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
        if not left or left.type != "member_expression" or not right or right.type not in syntax.ARROW_TYPES:
            continue
        obj, prop = syntax.obj_of(left), syntax.prop_of(left)
        if obj and obj.type == "identifier" and prop and obj.end_byte - obj.start_byte <= 80:
            return syntax.text(obj, source), syntax.text(prop, source)
    return None


def examples(root, target, line, paths, *, trigger=""):
    """Use an enclosing declaration, not the model's guess at the operation."""
    from .generalpackage import _safe

    lang = _language(target)
    if not lang or Path(target).is_absolute() or not all(_safe(part) for part in Path(target).parts):
        return []
    source = _read(root, target).encode()
    method = _assigned_method(source, lang, line) if syntax.family(lang) == "ts" else None
    if method:
        receiver, name = method
    else:
        decls = [fn for fn in syntax.functions(target, source) if fn.lo <= line <= fn.hi]
        if not decls:
            return []
        name = min(decls, key=lambda fn: fn.hi - fn.lo).name
    if not name.isidentifier() or len(name) > 80:
        return []
    if lang == "rust":
        paths = [target, *paths]
    best = []
    terms = set(re.findall(r"[a-z]{4,}", trigger.lower())) - {"this", "that", "when", "with", "from", "then"}
    for path in paths:
        test_lang = _language(path)
        if syntax.family(test_lang) != syntax.family(lang):
            continue
        if Path(path).is_absolute() or not all(_safe(part) for part in Path(path).parts):
            continue
        data = source if path == target else _read(root, path).encode()
        if name.encode() not in data:
            continue
        tree = syntax.parser(test_lang).parse(data)
        match = None
        score = -1
        seen = set()
        for node in syntax._walk(tree.root_node):
            if _call(node) != name:
                continue
            if method:
                _, obj = syntax.call_parts(node)
                if not obj or obj.type != "identifier" or syntax.text(obj, data) != receiver:
                    continue
            owner = _test(node, test_lang)
            if not owner or owner.start_byte in seen:
                continue
            seen.add(owner.start_byte)
            # Prefer a test named after the operation over incidental usage.
            label = owner.child_by_field_name("name")
            named = label and name.lower() in label.text.decode("utf8", "replace").lower()
            excerpt = data[owner.start_byte:min(owner.end_byte, owner.start_byte + 2048)]
            words = set(re.findall(r"[a-z]{4,}", excerpt.decode("utf8", "replace").lower()))
            relevance = len(terms & words) + int(bool(named))
            if relevance > score:
                score, match = relevance, (owner, node)
        if match:
            owner, node = match
            # Keep setup factories visible even in long tests.
            calls = []
            for step in syntax._walk(owner):
                if step.start_byte >= node.start_byte:
                    break
                callee = _call(step)
                if callee and callee.isidentifier() and callee not in {"it", "test"} and callee not in calls:
                    calls.append(callee)
                    if len(calls) == 6:
                        break
            best.append({"test": path, "start": owner.start_point[0] + 1,
                         "preceding_calls": calls, "target": ".".join(method) if method else name,
                         "line": node.start_point[0] + 1})
        if len(best) == 2:
            break
    return best
