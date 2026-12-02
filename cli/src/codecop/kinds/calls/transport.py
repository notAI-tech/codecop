"""Where a Go client's transport comes from, when it is not visible at the site.

`&http.Client{Transport: X}` without `Timeout` hangs only if X has no timeouts of its own. When X is an `&http.Transport{}`
literal (or absent: net/http's default) CodeCop sees it; when X is built by an imported package (a dependency's pooled
transport), passed in by the caller (a dependency-injected client), or read from a field set elsewhere, its timeouts are
not in the code CodeCop read: the site is a flag ("timeout not visible in this repository"), never a verified hang.

Reads the file with tree-sitter; nothing of the repository runs.
"""

from __future__ import annotations

import re
from pathlib import Path

from ..regex.extract import _ancestors, _line, _t, _walk, parser

STD_TRANSPORT = {"http.DefaultTransport"}
# the field of a wrapping RoundTripper that holds the transport it wraps
WRAPPED = re.compile(r"(?i)transport|underlying|next|base|wrapped|inner|delegate|parent|^rt$|roundtripper")


def _module(root: Path) -> str:
    try:
        m = re.search(r"(?m)^module\s+(\S+)", (Path(root) / "go.mod").read_text(errors="replace"))
    except OSError:
        return ""
    return m.group(1) if m else ""


def _imports(tree) -> dict[str, str]:
    out = {}
    for n in _walk(tree.root_node):
        if n.type == "import_spec":
            path = _t(n.child_by_field_name("path")).strip('"`')
            alias = _t(n.child_by_field_name("name")) or path.rstrip("/").split("/")[-1]
            out[alias] = path
    return out


def _params(fn) -> set[str]:
    out = set()
    for field in ("parameters", "receiver"):
        p = fn.child_by_field_name(field) if fn is not None else None
        for d in _walk(p) if p is not None else []:
            if d.type == "parameter_declaration":
                out |= {_t(c) for c in d.children_by_field_name("name")}
    return out


def _receiver(fn) -> str:
    r = fn.child_by_field_name("receiver") if fn is not None and fn.type == "method_declaration" else None
    for d in _walk(r) if r is not None else []:
        if d.type == "parameter_declaration":
            names = d.children_by_field_name("name")
            return _t(names[0]) if names else ""
    return ""


def _assigned(fn, name: str):
    """The expression `name := expr` / `name = expr` / `var name = expr` in the function (the first), else None."""
    for n in _walk(fn) if fn is not None else []:
        if n.type in ("short_var_declaration", "assignment_statement"):
            left, right = n.child_by_field_name("left"), n.child_by_field_name("right")
            names = [_t(c) for c in (left.named_children if left is not None else [])]
            if name in names and right is not None and right.named_children:
                vals = right.named_children
                return vals[min(names.index(name), len(vals) - 1)]
        if n.type == "var_spec" and name in [_t(c) for c in n.children_by_field_name("name")]:
            v = n.child_by_field_name("value")
            if v is not None and v.named_children:
                return v.named_children[0]
    return None


def _source(node, fn, imports: dict, module: str, depth: int = 0) -> tuple[str, str]:
    """(where, words) of the first part of a transport expression that CodeCop cannot see into; ('', '') when all of it is
    visible (an http.Transport literal, net/http's default)."""
    if node is None or depth > 3:
        return "", ""
    text = _t(node).strip()
    if text in STD_TRANSPORT or re.fullmatch(r"&?\s*http\.Transport\s*\{.*", text, re.S):
        return "", ""
    params, recv = _params(fn), _receiver(fn)
    while node.type in ("literal_element", "parenthesized_expression") and node.named_children:
        node = node.named_children[0]
    if node.type == "unary_expression" and node.named_children:
        node = node.named_children[-1]
    if node.type == "composite_literal":
        # a wrapping RoundTripper (&authTransport{token: .., underlying: X}): what it wraps decides, not its credentials
        body = node.child_by_field_name("body")
        kept = [el.named_children[-1] for el in (body.named_children if body is not None else [])
                if el.type == "keyed_element" and len(el.named_children) >= 2 and WRAPPED.search(_t(el.named_children[0]))]
        for v in kept:
            got = _source(v, fn, imports, module, depth + 1)
            if got[0]:
                return got
        if kept:
            return "", ""
    for n in _walk(node):
        if n.type == "composite_literal" and _t(n.child_by_field_name("type")) == "http.Transport":
            continue
        if n.type == "call_expression":
            f = _t(n.child_by_field_name("function"))
            pkg = f.split(".")[0] if "." in f else ""
            path = imports.get(pkg, "")
            if path and "." in path.split("/")[0] and not (module and path.startswith(module)):
                return "dependency", f"built by {f} from the dependency {path}"
            if path and module and path.startswith(module):
                return "elsewhere", f"built by {f} in this repository (not followed)"
        if n.type == "selector_expression":
            base = _t(n.child_by_field_name("operand"))
            if base in params and base != recv:
                return "parameter", f"passed in by the caller ({_t(n)})"
            if base == recv and recv:
                return "elsewhere", f"a field set elsewhere ({_t(n)})"
        if n.type == "identifier" and n.parent is not None and n.parent.type not in ("selector_expression", "field_identifier"):
            name = _t(n)
            if name in params and name != recv:
                return "parameter", f"passed in by the caller ({name})"
            v = _assigned(fn, name)
            if v is not None and v is not node:
                got = _source(v, fn, imports, module, depth + 1)
                if got[0]:
                    return got
    return "", ""


def go_client_transport(root, rel: str, line: int) -> tuple[str, str]:
    """(where, words) for the `http.Client{...}` literal at rel:line: where its Transport comes from when CodeCop cannot see
    its timeouts ('dependency', 'parameter', 'elsewhere'), else ('', '')."""
    try:
        src = (Path(root) / rel).read_bytes()
    except OSError:
        return "", ""
    tree = parser("go").parse(src)
    for n in _walk(tree.root_node):
        if n.type != "composite_literal" or _line(n) != int(line) or _t(n.child_by_field_name("type")) != "http.Client":
            continue
        body = n.child_by_field_name("body")
        tr = None
        for el in body.named_children if body is not None else []:
            if el.type == "keyed_element" and el.named_children and _t(el.named_children[0]) == "Transport":
                tr = el.named_children[-1]
        if tr is None:
            return "", ""
        fn = next((a for a in _ancestors(n) if a.type in ("function_declaration", "method_declaration", "func_literal")), None)
        return _source(tr, fn, _imports(tree), _module(Path(root)))
    return "", ""
