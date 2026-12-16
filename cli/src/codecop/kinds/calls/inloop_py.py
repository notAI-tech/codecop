"""Calls in a loop for Python, the clients the constructor rule misses (docs/kinds.md 9): an HTTP client that reaches the
function as a typed value rather than being built where it is used. `ast` only.

  a parameter      `async def f(client: httpx.AsyncClient, ...)`, also `Optional[...]`, `X | None` and a quoted annotation
  an attribute     `self.session` where the class annotates it (`session: aiohttp.ClientSession`) or `__init__` stores a
                   typed parameter (`self.session = session`)

The type names are the ones the constructor rule knows (`inloop.HTTP_CLIENTS`, `inloop.SDK_CLIENTS`).
"""

from __future__ import annotations

import ast

from ... import pywalk


def _annotation(a, al, known, canon) -> str:
    """The known client type an annotation names ('' for none)."""
    if a is None:
        return ""
    if isinstance(a, ast.Constant) and isinstance(a.value, str):
        try:
            a = ast.parse(a.value, mode="eval").body
        except SyntaxError:
            return ""
    if isinstance(a, ast.Subscript):                      # Optional[X], Annotated[X, ...]
        inner = a.slice.elts[0] if isinstance(a.slice, ast.Tuple) and a.slice.elts else a.slice
        return _annotation(inner, al, known, canon)
    if isinstance(a, ast.BinOp) and isinstance(a.op, ast.BitOr):
        return _annotation(a.left, al, known, canon) or _annotation(a.right, al, known, canon)
    if isinstance(a, (ast.Name, ast.Attribute)):
        c = canon(al.resolve(a))
        return c if c in known else ""
    return ""


class Typed:
    """The typed clients of one file: `of(receiver, function, class)` answers the client type of a name or `self.attr`."""

    def __init__(self, tree, al, known, canon):
        self.al, self.known, self.canon = al, known, canon
        self._params: dict = {}
        self._attrs: dict = {}
        for cls in (n for n in pywalk.statements(tree) if isinstance(n, ast.ClassDef)):
            got = {}
            for st in cls.body:
                if isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name):
                    c = _annotation(st.annotation, al, known, canon)
                    if c:
                        got[st.target.id] = c
            for fn in (n for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "__init__"):
                params = self.params(fn)
                for a in ast.walk(fn):
                    tgt = a.targets[0] if isinstance(a, ast.Assign) and len(a.targets) == 1 else a.target if isinstance(a, ast.AnnAssign) else None
                    if isinstance(tgt, ast.Attribute) and isinstance(tgt.value, ast.Name) and tgt.value.id == "self":
                        c = _annotation(a.annotation, al, known, canon) if isinstance(a, ast.AnnAssign) else ""
                        v = a.value
                        if not c and isinstance(v, ast.Name):
                            c = params.get(v.id, "")
                        if c:
                            got[tgt.attr] = c
            self._attrs[cls] = got

    def params(self, fn) -> dict:
        if fn not in self._params:
            args = fn.args.args + fn.args.kwonlyargs + fn.args.posonlyargs
            self._params[fn] = {a.arg: c for a in args if (c := _annotation(a.annotation, self.al, self.known, self.canon))}
        return self._params[fn]

    def of(self, recv, fn, cls) -> str:
        if isinstance(recv, ast.Name):
            return self.params(fn).get(recv.id, "")
        if isinstance(recv, ast.Attribute) and isinstance(recv.value, ast.Name) and recv.value.id == "self" and cls is not None:
            return self._attrs.get(cls, {}).get(recv.attr, "")
        return ""


__all__ = ["Typed"]
