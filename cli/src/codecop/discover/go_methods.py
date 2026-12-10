"""Go: SQL fragments returned by methods called on an interface or a struct value.

`fmt.Sprintf(q, scope.SQLFragment())` where `scope` is a parameter of interface type `Scoper`: the text is whatever
the implementations of `SQLFragment` return. When every implementation in the repository (test and mock files left
out) returns constant text, the call stands for that text: one text is substituted, several become alternatives
(`Res.alts`), one complete statement per alternative, as for if / else arms. The same holds for a method of a named
struct type (`filter *ItemFilter`) when the package has several methods of that name on different types.

A `if f == nil { return "TRUE" }` guard on the receiver is a default for a missing value, not a variant of the
fragment: its return is left out when the method has other returns.

An implementation that computes its text (reads a field, calls something that is not constant) leaves the call a
run-time part, as before.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from tree_sitter import Node

from .base import is_test_path, part_text

if TYPE_CHECKING:
    from .go import GoFile, Res

# The most implementations of one method looked at for one call. A setting: `[discover] go_max_implementations`.
DEFAULT_MAX_IMPLEMENTATIONS = 40
MAX_IMPLEMENTATIONS = DEFAULT_MAX_IMPLEMENTATIONS


def _is_mock(rel: str) -> bool:
    low = rel.lower()
    return any(seg.startswith("mock") or seg.endswith("mock") or seg.endswith("mocks") for seg in low.replace("\\", "/").split("/")) \
        or low.endswith("_mock.go") or "/mock_" in low or low.startswith("mock_")


class MethodIndex:
    """Per run: methods by (package dir, receiver type), and method names of each interface type."""

    def __init__(self, files: dict) -> None:
        from .go import FUNC_DECL, recv_type, _txt
        self.methods: dict[tuple[str, str], dict[str, tuple["GoFile", Node]]] = {}
        self.ifaces: dict[tuple[str, str], set[str]] = {}
        self.by_name: dict[str, list[tuple[str, str]]] = {}
        for rel, gf in files.items():
            skip = is_test_path(rel) or _is_mock(rel)
            for n in gf.root.named_children:
                if n.type == "type_declaration":
                    for spec in n.named_children:
                        typ = spec.child_by_field_name("type") if spec.type == "type_spec" else None
                        nm = spec.child_by_field_name("name") if spec.type == "type_spec" else None
                        if typ is None or nm is None or typ.type != "interface_type":
                            continue
                        names = {_txt(m.child_by_field_name("name")) for m in typ.named_children
                                 if m.type == "method_elem" and m.child_by_field_name("name") is not None}
                        self.ifaces.setdefault((gf.dir, _txt(nm)), set()).update(names)
                elif n.type == FUNC_DECL[1] and not skip:
                    nm = n.child_by_field_name("name")
                    t = recv_type(n)
                    if nm is None or not t:
                        continue
                    key = (gf.dir, t)
                    name = _txt(nm)
                    own = self.methods.setdefault(key, {})
                    if name not in own:
                        own[name] = (gf, n)
                        self.by_name.setdefault(name, []).append(key)

    def implementations(self, dir: str, typ: str, name: str) -> list[tuple["GoFile", Node]] | None:
        """The methods a call `x.name()` can run when `x` has type `typ` declared in `dir`; None when unknown."""
        own = self.methods.get((dir, typ))
        if own is not None and name in own:
            return [own[name]]
        need = self.ifaces.get((dir, typ))
        if need is None or name not in need:
            return None
        out = []
        for key in self.by_name.get(name, ()):
            have = self.methods.get(key) or {}
            if need <= have.keys():
                out.append(have[name])
        return out or None


def _index(gf: "GoFile") -> MethodIndex:
    ctx = gf.ctx
    idx = getattr(ctx, "_method_index", None)
    if idx is None or idx[0] != len(ctx.files):
        idx = (len(ctx.files), MethodIndex(ctx.files))
        ctx._method_index = idx
    return idx[1]


def _declared_type(gf: "GoFile", recv: Node) -> tuple[str, str] | None:
    """(package dir, type name) of a parameter, receiver or `x := &T{}` local used as a call's receiver."""
    from .go import _strip_parens, _txt, param_type
    if recv.type != "identifier" or _txt(recv) in gf.imports:
        return None
    name = _txt(recv)
    local = gf._local(name, recv)
    if local is None:
        return None
    decl = local[1]
    raw = ""
    if decl.kind == "param":
        func = decl.node
        raw = param_type(func, name)
        if not raw:
            r = func.child_by_field_name("receiver")
            for p in (r.named_children if r is not None else ()):
                if any(_txt(c) == name for c in p.children_by_field_name("name")):
                    t = p.child_by_field_name("type")
                    raw = _txt(t) if t is not None else ""
    elif decl.kind == "decl" and decl.index < 0 and decl.value is not None:
        v = _strip_parens(decl.value)
        if v is not None and v.type == "unary_expression" and v.named_children:
            v = v.named_children[0]
        if v is not None and v.type == "composite_literal":
            t = v.child_by_field_name("type")
            raw = _txt(t) if t is not None else ""
    raw = raw.lstrip("*").split("[")[0].strip()
    if not raw or raw.startswith(("...", "[", "map", "func", "chan", "interface", "struct")):
        return None
    if "." in raw:
        alias, typ = raw.split(".", 1)
        path = gf.imports.get(alias)
        target = gf.ctx.import_dir(gf.dir, path) if path else None
        return (target, typ) if target is not None else None
    return gf.dir, raw


def _nil_guard(ret: Node, func: Node, recv_name: str) -> bool:
    """The return sits in `if <receiver> == nil { ... }`."""
    from .go import _txt
    if not recv_name:
        return False
    n = ret.parent
    while n is not None and n.id != func.id:
        if n.type == "if_statement":
            cond = n.child_by_field_name("condition")
            if cond is not None and " ".join(_txt(cond).split()) == f"{recv_name} == nil":
                return True
        n = n.parent
    return False


def _returns(owner: "GoFile", func: Node, args: list[Node], gf: "GoFile", at: Node | None, depth: int) -> list[str] | None:
    """Every text the method can return, or None when one of its returns is not constant."""
    from .go import MAX_DEPTH, _ph, _txt, _walk, param_names
    body = func.child_by_field_name("body")
    if body is None or depth + 1 > MAX_DEPTH:
        return None
    key = ("fn", func.id)
    ctx = owner.ctx
    if key in ctx.resolving:
        return None
    recv_name = ""
    r = func.child_by_field_name("receiver")
    for p in (r.named_children if r is not None else ()):
        for c in p.children_by_field_name("name"):
            recv_name = _txt(c)
    rets = []
    for n in _walk(body, stop=("func_literal",)):
        if n.type != "return_statement" or not n.named_children:
            continue
        exprs = n.named_children[0].named_children if n.named_children[0].type == "expression_list" else n.named_children
        if not exprs:
            continue
        rets.append((n, exprs[0]))
    kept = [x for x in rets if not _nil_guard(x[0], func, recv_name)]
    rets = kept or rets
    if not rets:
        return None
    env = {}
    for i, pname in enumerate(param_names(func)):
        if pname and i < len(args) and args[i].type != "variadic_argument":
            env[pname] = gf.resolve(args[i], at, depth + 1) or _ph(args[i])
    ctx.resolving.add(key)
    saved = ctx.env.get(func.id)
    ctx.env[func.id] = env
    texts: list[str] = []
    try:
        for ret, expr in rets:
            res = owner.resolve(expr, ret, depth + 1)
            if res is None:
                return None
            options = res.alts if res.alts else ([res.text] if not res.dynamic else None)
            if options is None:
                return None
            for t in options:
                if t not in texts:
                    texts.append(t)
        for _, expr in rets:
            owner._consume(expr)
        return texts
    finally:
        ctx.resolving.discard(key)
        if saved is None:
            ctx.env.pop(func.id, None)
        else:
            ctx.env[func.id] = saved


def method_text(gf: "GoFile", call: Node, name: str, recv: Node, args: list[Node], at: Node | None, depth: int) -> "Res | None":
    """The text of `recv.name(args)` when every implementation returns constant text; None otherwise."""
    from .go import MAX_VARIANTS, Res, _txt
    from .base import trim
    found = _declared_type(gf, recv)
    if found is None:
        return None
    impls = _index(gf).implementations(found[0], found[1], name)
    if not impls or len(impls) > MAX_IMPLEMENTATIONS:
        return None
    texts: list[str] = []
    for owner, func in impls:
        got = _returns(owner, func, args, gf, at, depth)
        if got is None:
            return None
        for t in got:
            if t not in texts:
                texts.append(t)
            if len(texts) > MAX_VARIANTS:
                return None
    if not texts:
        return None
    if len(texts) == 1:
        return Res(texts[0], False, True)
    # the longest text first: the arm that adds a condition (a tenant filter) before the one that adds none
    texts.sort(key=len, reverse=True)
    return Res("«" + part_text(_txt(call)).replace("»", ">") + "»", True, True, False, texts)
