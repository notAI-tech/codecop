"""Bounded specialisation of a Python SQL template from source-level bindings.

Keep a row of bindings together. Two attributes of the same receiver change together,
as do the arguments of a single helper call. Never take a product of unrelated names.
"""
from __future__ import annotations

import re
from collections import defaultdict

from .. import filecache
from .base import is_test_path
from .python import FUNC_TYPES, LITERAL_NAME, _txt, _walk

_REF = re.compile(r"(?:[A-Za-z_]\w*\.)*([A-Za-z_]\w*)")
_TYPE = re.compile(r"(?:typing\.)?[Tt]ype\[([\w.]+)\]")


def _ref(node):
    if node is None:
        return None
    match = _REF.fullmatch(_txt(node))
    return match[1] if match else None


def _members(node):
    if node and node.type == "tuple":
        names = [_ref(c) for c in node.named_children if c.type != "comment"]
        if all(names):
            return names
    return []


def class_facts(pf):
    """Cache only immutable identifiers and class references, never executable objects."""
    if is_test_path(pf.rel) or not any(c.type in ("class_definition", "decorated_definition") for c in pf.root.named_children):
        return []
    facts = []
    forwards = defaultdict(lambda: defaultdict(list))
    for call in pf.calls:
        fn = call.child_by_field_name("function")
        if not fn or fn.type != "attribute" or _txt(fn.child_by_field_name("object")) != "super()":
            continue
        method = pf._enclosing(call, FUNC_TYPES)
        cls = pf._enclosing(call, ("class_definition",))
        if cls and method:
            forwards[cls.id][_ref(fn.child_by_field_name("attribute"))].append(_ref(method.child_by_field_name("name")))
    local = {_ref(c.child_by_field_name("name")) for c in pf.root.named_children if c.type == "class_definition"}
    for cls in pf.root.named_children:
        if cls.type == "decorated_definition":
            cls = cls.child_by_field_name("definition")
        if not cls or cls.type != "class_definition":
            continue
        name, body = cls.child_by_field_name("name"), cls.child_by_field_name("body")
        if not name or not body:
            continue
        bases = cls.child_by_field_name("superclasses")
        parents = []
        for node in bases.named_children if bases else ():
            base = node.child_by_field_name("value") if node.type == "subscript" else node
            parent = _ref(base)
            if parent and (_txt(base).split(".")[0] in pf.imports or parent in local):
                parents.append(parent)
        attrs, groups, pairs, methods = {}, {}, [], []
        for statement in body.named_children:
            if statement.type == "decorated_definition":
                statement = statement.child_by_field_name("definition")
            if not statement:
                continue
            if statement.type == "function_definition":
                methods.append(_ref(statement.child_by_field_name("name")))
            if statement.type != "expression_statement" or not statement.named_children:
                continue
            assign = statement.named_children[0]
            if assign.type != "assignment":
                continue
            left, right = assign.child_by_field_name("left"), assign.child_by_field_name("right")
            if not left or not right or left.type != "identifier":
                continue
            key = _txt(left)
            if right.type == "tuple":
                members = _members(right)
                if members:
                    groups[key] = members
                for pair in right.named_children:
                    if pair.type == "tuple" and len(pair.named_children) == 2:
                        owner, targets = pair.named_children
                        if _ref(owner) and _members(targets):
                            pairs.append([_ref(owner), _members(targets)])
            if right.type == "string":
                value = pf._class_literal(left, key)
                if value:
                    attrs[key] = value
        facts.append([_txt(name), parents, attrs, groups, pairs, methods, dict(forwards[cls.id])])
    return facts


class Classes:
    def __init__(self, files):
        self.by_name = {}
        self.children = defaultdict(list)
        self.targets = defaultdict(list)
        for info in files:
            for name, bases, attrs, groups, pairs, methods, forwards in info.get("classes", ()):
                self.by_name[name] = None if name in self.by_name else [attrs, groups, methods, forwards]
                for base in bases:
                    self.children[base].append(name)
                for owner, targets in pairs:
                    self.targets[owner].extend(targets)

    def descendants(self, name, method=""):
        todo, seen = [(name, {method})], set()
        while todo:
            current, active = todo.pop()
            if current in seen:
                continue
            seen.add(current)
            entry = self.by_name.get(current)
            if not entry:
                continue
            if current != name and method:
                # An override cuts the inheritance path unless it forwards to the parent.
                # Forwarding may happen through a differently named helper.
                overrides, forwards = entry[2:]
                active = (active - set(overrides)) | {f for m in active for f in forwards.get(m, ())}
                if not active:
                    continue
            yield current
            todo.extend((c, active) for c in self.children.get(current, ()))

    def choices(self, owner, method, target, group):
        """A typed dispatch table pairs handlers with models. A model tuple bounds a loop."""
        types = set(self.descendants(target)) if target else set()
        rows = []
        for receiver in self.descendants(owner, method):
            attrs, groups = self.by_name[receiver][:2]
            if group:
                models = groups.get(group, [])
            elif target:
                models = [m for m in self.targets.get(receiver, ()) if m in types]
                if not models and types == {target}:
                    models = [target]
            else:
                models = [None]
            for model in models:
                if model and not self.by_name.get(model):
                    continue
                rows.append([attrs, self.by_name[model][0] if model else {}])
        return rows


def _aliases(func, anchor):
    """Straight-line aliases, including parallel unpacking. Reject reassigned names."""
    aliases, seen = {}, set()
    body = func.child_by_field_name("body")
    for assign in _walk(body, stop=FUNC_TYPES) if body else ():
        if assign.type not in ("assignment", "augmented_assignment", "for_statement", "named_expression"):
            continue
        left = assign.child_by_field_name("left") or assign.child_by_field_name("name")
        right = assign.child_by_field_name("right")
        if not left:
            continue
        keys = left.named_children if left.type in ("tuple_pattern", "pattern_list") else [left]
        values = right.named_children if right and right.type in ("tuple", "expression_list") else [right]
        for i, key in enumerate(keys):
            if key.type != "identifier":
                continue
            name = _txt(key)
            if (name in seen or assign.end_byte > anchor.start_byte or assign.parent.parent != body
                    or assign.type != "assignment" or len(keys) != len(values) or not values[i]):
                aliases[name] = ""
            else:
                aliases[name] = _txt(values[i]) if values[i].type == "attribute" else ""
            seen.add(name)
    return aliases


def _params(func):
    params = func.child_by_field_name("parameters")
    for param in params.named_children if params else ():
        if param.type == "identifier":
            yield _txt(param), ""
        elif param.type in ("typed_parameter", "default_parameter", "typed_default_parameter"):
            name = param.child_by_field_name("name") or param.named_children[0]
            hint = param.child_by_field_name("type")
            match = _TYPE.fullmatch(_txt(hint)) if hint else None
            yield _txt(name), match[1].split(".")[-1] if match else ""
        else:
            break


def _literal_calls(pf, func, cls, method, params, aliases, limit):
    """Literal tuples passed directly to one private helper. A runtime argument
    in any visible call keeps that parameter dynamic across the helper."""
    if not method.startswith("_") or method.startswith("__"):
        return
    parent = cls.child_by_field_name("body") if cls else pf.root
    if not parent or func.parent != parent:
        return
    if sum(c.type == "function_definition" and _ref(c.child_by_field_name("name")) == method
           for c in parent.named_children) != 1:
        return
    keys = list(params)[1:] if cls else list(params)
    wanted = f"{next(iter(params))}.{method}" if cls else method
    rows = []
    for call in pf.calls:
        fn, args = call.child_by_field_name("function"), call.child_by_field_name("arguments")
        if not fn or not args or _txt(fn) != wanted:
            continue
        if cls and pf._enclosing(call, ("class_definition",)) != cls:
            continue
        row = {}
        for i, arg in enumerate(a for a in args.named_children if a.type != "comment"):
            if arg.type in ("dictionary_splat", "list_splat"):
                return
            if arg.type == "keyword_argument":
                key, arg = _ref(arg.child_by_field_name("name")), arg.child_by_field_name("value")
            elif i < len(keys):
                key = keys[i]
            else:
                break
            match = LITERAL_NAME.fullmatch(_txt(arg)) if arg and arg.type == "string" else None
            if match and key in keys and key not in aliases:
                row[key] = match[2]
        if not row or len(rows) >= limit:
            return
        rows.append(row)
    if rows:
        common = set.intersection(*(set(row) for row in rows))
        if common:
            for row in rows:
                yield {key: row[key] for key in common}


def bindings(pf, anchor, limit):
    """Yield one correlated environment at a time, never a cartesian product."""
    func = pf._enclosing(anchor, FUNC_TYPES)
    if not func or func.type != "function_definition":
        return
    cls = pf._enclosing(func, FUNC_TYPES + ("class_definition",))
    method, params = _ref(func.child_by_field_name("name")), dict(_params(func))
    if not method or not params or (cls and cls.type != "class_definition"):
        return
    aliases = _aliases(func, anchor)
    receiver = next(iter(params))
    if cls and (receiver not in ("self", "cls") or receiver in aliases):
        return
    yield from _literal_calls(pf, func, cls, method, params, aliases, limit)
    if not cls:
        return
    owner = _ref(cls.child_by_field_name("name"))
    typed = [(arg, typ) for arg, typ in params.items() if typ and arg not in aliases]
    param, target = typed[0] if len(typed) == 1 else ("", "")
    lookup = pf.classes.choices
    rows = filecache.probe("python.classes", lookup, owner, method, target, "")
    if len(rows) <= limit:
        for attrs, model in rows:
            env = {f"{receiver}.{k}": v for k, v in attrs.items()}
            env.update({f"{param}.{k}": v for k, v in model.items()})
            env.update({k: env[v] for k, v in aliases.items() if v in env})
            if env:
                yield env
    # Pass a class attribute through a private helper invoked inside a bounded model loop.
    if not method.startswith("_") or len(params) < 2:
        return
    for call in pf.calls:
        fn = call.child_by_field_name("function")
        if not fn or _txt(fn) != f"{receiver}.{method}" or pf._enclosing(call, ("class_definition",)) != cls:
            continue
        loop = pf._enclosing(call, FUNC_TYPES + ("for_statement",))
        if not loop or loop.type != "for_statement":
            continue
        name, source = loop.child_by_field_name("left"), loop.child_by_field_name("right")
        if not name or not source or source.type != "attribute" or _txt(source.child_by_field_name("object")) != receiver:
            continue
        group = _ref(source)
        args = call.child_by_field_name("arguments")
        if not group or not args or pf._scope_assigns(loop).get(_txt(name)):
            continue
        refs = {}
        for key, arg in zip(list(params)[1:], (a for a in args.named_children if a.type != "comment")):
            if arg.type != "attribute":
                break
            if key not in aliases and _txt(arg.child_by_field_name("object")) == _txt(name):
                refs[key] = _ref(arg)
        if refs:
            rows = filecache.probe("python.classes", lookup, owner, method, "", group)
            if len(rows) <= limit:
                for _, attrs in rows:
                    yield {key: attrs[attr] for key, attr in refs.items() if attr in attrs}
