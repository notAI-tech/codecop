"""Resolve direct React Query callbacks and their default API paths without executing JS."""
from functools import lru_cache
import re

from tree_sitter import Parser

from ..kinds.ui.inventory import parse_imports
from ..kinds.ui.markup import LANG_TSX
from ..learnings import refuse_reason
from .source_trace import step


def _text(node):
    return node.text.decode("utf8", "replace") if node else ""


def _line(node):
    return node.start_point.row + 1


def _args(call):
    args = call.child_by_field_name("arguments") if call else None
    return [n for n in args.named_children if n.type != "comment"] if args else []


def literals(node):
    call = node.child_by_field_name("value")
    args = _args(call)
    if any(n.type == "spread_element" for n in args):
        return ()
    return tuple(_text(n)[1:-1] if n.type == "string" and "\\" not in _text(n) else None for n in args)


def _one(nodes):
    values = list(nodes)
    return values[0] if len(values) == 1 else None


def _declarations(fn):
    for line in fn.child_by_field_name("body").named_children:
        if line.type == "lexical_declaration":
            yield from (n for n in line.named_children if n.type == "variable_declarator")


def _returned(fn):
    stmt = _one(n for n in fn.child_by_field_name("body").named_children if n.type == "return_statement")
    return stmt.named_children[0] if stmt and stmt.named_children else None


def _first_param(fn):
    params = fn.child_by_field_name("parameters")
    if params and params.named_children:
        return _text(params.named_children[0].child_by_field_name("pattern"))
    return _text(fn.child_by_field_name("parameter"))


def _prop(obj, key):
    if not obj or obj.type != "object":
        return None
    return _one(p.child_by_field_name("value") for p in obj.named_children
                if p.type == "pair" and _text(p.child_by_field_name("key")) == key)


def _branch(fn, arg, values):
    if arg.type != "ternary_expression":
        return arg
    test = arg.child_by_field_name("condition")
    match = re.fullmatch(r"""(\w+)\s*===\s*['"]([\w-]+)['"]""", _text(test))
    if not match:
        return None
    params = [n for n in fn.child_by_field_name("parameters").named_children if n.type != "comment"]
    for param, value in zip(params, values):
        if _text(param.child_by_field_name("pattern")) == match[1] and value is not None:
            # The literal at the call site only constrains an unchanged parameter.
            if re.search(r"\b" + re.escape(match[1]) + r"\s*(?:=(?!=)|[+\-*/]=|\+\+|--)",
                         _text(fn.child_by_field_name("body"))):
                return None
            return arg.child_by_field_name("consequence" if value == match[2] else "alternative")


def _route(node):
    if not node or node.type not in ("template_string", "string"):
        return ""
    url = re.sub(r"\$\{([a-zA-Z_]\w*)\}", r"[\1]", _text(node)[1:-1])
    return url if re.fullmatch(r"/(?:[\w-]+|\[\w+\])(?:/(?:[\w-]+|\[\w+\]))*", url) and not refuse_reason(url) else ""


def resolver(imported):
    @lru_cache(None)
    def exports(body):
        tree = Parser(LANG_TSX).parse(body.encode())
        return [n for n in tree.root_node.named_children if n.type == "export_statement"]

    def function(body, name):
        return _one(d for n in exports(body) if (d := n.child_by_field_name("declaration"))
                    and d.type == "function_declaration" and not d.has_error
                    and _text(d.child_by_field_name("name")) == name)

    def load(path, body, key):
        target, source, name = imported(path, parse_imports(body), key)
        return target, source, function(source, name)

    def default_base(path, body, fn, method):
        # Require a connected chain from the destructured method to the URL builder.
        binding = _one(n for n in _declarations(fn) if any(
            c.type == "shorthand_property_identifier_pattern" and _text(c) == method
            for c in n.child_by_field_name("name").named_children))
        if not binding or not binding.child_by_field_name("value"):
            return
        factory = _text(binding.child_by_field_name("value").child_by_field_name("function"))
        mod, src, client = load(path, body, factory)
        get = _prop(_returned(client), method) if client else None
        if not get or not _args(get):
            return
        callback = _args(get)[0]
        if callback.type != "arrow_function" or callback.child_by_field_name("body").type != "statement_block":
            return
        ret = _returned(callback)
        wrap = re.match(r"httpGet\((\w+)\((\w+)\)", _text(ret))
        if not wrap or wrap[2] != _first_param(callback):
            return
        builder = _one(n.child_by_field_name("value") for n in _declarations(client)
                       if _text(n.child_by_field_name("name")) == wrap[1])
        if not builder or builder.type != "arrow_function" or builder.child_by_field_name("body").type != "statement_block":
            return
        called = _returned(builder)
        if (not called or called.type != "call_expression" or len(_args(called)) != 1
                or _text(_args(called)[0]) != _first_param(builder)):
            return
        key = _text(called.child_by_field_name("function"))
        base_file, _, base = load(mod, src, key)
        if not base:
            return
        final = re.fullmatch(r"joinPath\((\w+),\s*(\w+)\)", _text(_returned(base)))
        if not final or final[2] != _first_param(base):
            return
        for n in _declarations(base):
            if _text(n.child_by_field_name("name")) != final[1]:
                continue
            val = n.child_by_field_name("value")
            if not val:
                return
            if val.type == "ternary_expression":
                val = val.child_by_field_name("alternative")
            prefix = re.fullmatch(r"""joinPath\(\w+,\s*['"](/[\w/-]+)['"]\)""", _text(val))
            if prefix and not refuse_reason(prefix[1]):
                return prefix[1], [step("client", factory + "." + method, mod, _line(ret)),
                                   step("client", key, mod, _line(called)),
                                   step("client", "Default prefix " + prefix[1], base_file, _line(val), "inferred")]

    def reexports(module, body, name):
        candidates = []
        for node in exports(body):
            source = _text(node.child_by_field_name("source"))[1:-1]
            named = re.match(r"export\s*\{([^}]+)\}\s*from\s", _text(node))
            if not source or not (re.match(r"export\s+\*\s+from\s", _text(node))
                                  or named and name in [s.strip() for s in named[1].split(",")]):
                continue
            path, src, _ = imported(module, {name: (source, name)}, name)
            if name in src and (target := function(src, name)):
                candidates.append((node, path, src, target))
        return candidates

    def resolve(module, body, name, values):
        trail = []
        fn = function(body, name)
        if not fn:
            candidates = reexports(module, body, name)
            if len(candidates) != 1:
                return {}
            node, path, src, fn = candidates[0]
            trail.append(step("client", name + " re-export", module, _line(node)))
            module, body = path, src
        result = _returned(fn)
        if not _args(result) or _text(result.child_by_field_name("function")) != "useQuery":
            return {}
        callback = _prop(_args(result)[0], "queryFn")
        if not callback or callback.type != "arrow_function" or _text(callback.child_by_field_name("parameters")) != "()":
            return {}
        call = callback.child_by_field_name("body")
        if not _args(call):
            return {}
        method = _text(call.child_by_field_name("function"))
        chosen = _branch(fn, _args(call)[0], values)
        url = _route(chosen)
        if not url:
            return {}
        trail.extend([step("hook", name, module, _line(fn)),
                      dict(step("client", url, module, _line(chosen)), _method="GET")])
        if method == "get":
            base = default_base(module, body, fn, method)
            if not base:
                return {}
            url = base[0] + url
            trail.extend(base[1])
        elif method != "fetch" or len(_args(call)) != 1:
            return {}
        return {url: trail}
    resolve.reexports = reexports
    return resolve
