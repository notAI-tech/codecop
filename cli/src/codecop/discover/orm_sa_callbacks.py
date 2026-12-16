"""Propagate statically supplied SQL predicates to the helper that executes them."""

from __future__ import annotations

import ast
from collections import defaultdict

from .orm_py import Mod, SETTINGS


def predicates(mod: Mod) -> dict:
    """Keep arguments correlated per call. An opaque caller keeps an unresolved variant."""
    if "lambda" not in mod.text:
        return {}
    calls = defaultdict(list)
    for call in ast.walk(mod.tree):
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id in mod.funcs:
            calls[call.func.id].append(call)
    out = {}
    for name, callers in calls.items():
        if len(callers) > SETTINGS["orm_generic_models"]:
            continue
        fn = mod.funcs[name]
        args = fn.args
        positional = [a.arg for a in (*args.posonlyargs, *args.args)]
        params = set(positional) | {a.arg for a in args.kwonlyargs}
        callbacks = {
            a.func.id for node in ast.walk(fn)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr in ("where", "having", "filter")
            for a in node.args if isinstance(a, ast.Call) and isinstance(a.func, ast.Name) and a.func.id in params
        }
        if not callbacks:
            continue
        variants = []
        for call in callers:
            supplied = dict(zip(positional, call.args))
            supplied.update({kw.arg: kw.value for kw in call.keywords})
            variant = {k: v for k, v in supplied.items() if k in callbacks and isinstance(v, ast.Lambda)}
            if variant not in variants:
                variants.append(variant)
        if any(variants):
            out[id(fn)] = variants
    return out
