"""Which client a Python expression is (`ast`; one file at a time): the constructor a name, a `self` attribute or a typed
parameter was built from. Shared by the calls-in-a-loop rule, the sync-client-in-async rule and the one-hop helper rule.

  a local         `client = httpx.AsyncClient()`, `async with aiohttp.ClientSession() as s:`
  a module name   `client = OpenAI()` at module level
  an attribute    `self.client = OpenAI()` anywhere in the class, or a typed attribute / parameter (inloop_py.Typed)
  a wrapper       `instructor.from_openai(OpenAI())`: a call that is handed a client it builds is that client
"""

from __future__ import annotations

import ast

from .inloop_py import Typed


def value_canon(v, al, known, canon) -> str:
    """The known client constructor a value is built with ('' for none)."""
    if isinstance(v, ast.Await):
        v = v.value
    if isinstance(v, ast.Call):
        c = canon(al.resolve(v.func))
        if c in known:
            return c
        return next((x for x in (value_canon(a, al, known, canon) for a in v.args[:1] if isinstance(a, ast.Call)) if x), "")
    if isinstance(v, ast.BoolOp):
        return next((c for c in (value_canon(x, al, known, canon) for x in v.values) if c), "")
    if isinstance(v, ast.IfExp):
        return value_canon(v.body, al, known, canon) or value_canon(v.orelse, al, known, canon)
    return ""


class Clients:
    def __init__(self, tree, al, known: set[str], canon):
        self.al, self.known, self.canon = al, known, canon
        self.parents: dict = {}
        for p in ast.walk(tree):
            for c in ast.iter_child_nodes(p):
                self.parents[c] = p
        self.module_names: dict[str, str] = {}
        for st in tree.body:
            if isinstance(st, (ast.Assign, ast.AnnAssign)) and st.value is not None:
                c = self._canon(st.value)
                for t in (st.targets if isinstance(st, ast.Assign) else [st.target]):
                    if c and isinstance(t, ast.Name):
                        self.module_names[t.id] = c
        self.class_attrs: dict = {}
        for cls in (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)):
            got = {}
            for a in ast.walk(cls):
                if isinstance(a, (ast.Assign, ast.AnnAssign)) and a.value is not None:
                    c = self._canon(a.value)
                    for t in (a.targets if isinstance(a, ast.Assign) else [a.target]):
                        if c and isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == "self":
                            got[t.attr] = c
            self.class_attrs[cls] = got
        self._locals: dict = {}
        self.typed = Typed(tree, al, known, canon)

    def _canon(self, v) -> str:
        return value_canon(v, self.al, self.known, self.canon)

    def chain(self, n):
        p = self.parents.get(n)
        while p is not None:
            yield p
            p = self.parents.get(p)

    def locals_of(self, fn) -> dict:
        if fn not in self._locals:
            got = {}
            for a in ast.walk(fn):
                if isinstance(a, ast.Assign):
                    c = self._canon(a.value)
                    for t in a.targets:
                        if c and isinstance(t, ast.Name):
                            got[t.id] = c
                elif isinstance(a, ast.withitem) and isinstance(a.optional_vars, ast.Name):
                    c = self._canon(a.context_expr)
                    if c:
                        got[a.optional_vars.id] = c
            self._locals[fn] = got
        return self._locals[fn]

    def class_of(self, fn):
        return next((a for a in self.chain(fn) if isinstance(a, ast.ClassDef)), None)

    def resolve(self, recv, fn) -> str:
        """The client a receiver expression is, inside `fn`."""
        cls = self.class_of(fn)
        if isinstance(recv, ast.Name):
            return self.locals_of(fn).get(recv.id) or self.module_names.get(recv.id, "") or self.typed.of(recv, fn, cls)
        if isinstance(recv, ast.Attribute) and isinstance(recv.value, ast.Name) and recv.value.id == "self":
            return (self.class_attrs.get(cls, {}).get(recv.attr, "") if cls is not None else "") or self.typed.of(recv, fn, cls)
        return ""


__all__ = ["Clients", "value_canon"]
