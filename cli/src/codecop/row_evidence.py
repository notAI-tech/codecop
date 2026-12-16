"""Read column names and scalar types from explicit assertions about stored rows.

A test may corroborate an existing production write. It never introduces a site, an identifier
to execute, or sample data. Read the assertion again on every discovery, including cache hits.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

from .discover.base import is_test_path
from .reconstruction_check import source_path


def _table(expr):
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id == "list" and len(expr.args) == 1:
        expr = expr.args[0]
    if isinstance(expr, ast.Attribute) and expr.attr == "rows" and isinstance(expr.value, ast.Subscript):
        sub = expr.value.slice
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
            return sub.value
    return None


def _assertions(tree):
    for fn in tree.body:
        if not isinstance(fn, ast.FunctionDef) or not fn.name.startswith("test"):
            continue
        bindings = {}
        for stmt in fn.body:
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                bindings[stmt.targets[0].id] = _table(stmt.value)
                continue
            if not isinstance(stmt, ast.Assert) or not isinstance(stmt.test, ast.Compare):
                continue
            cmp = stmt.test
            if len(cmp.ops) != 1 or not isinstance(cmp.ops[0], ast.Eq):
                continue
            left, right = cmp.left, cmp.comparators[0]
            for expr, expected in ((left, right), (right, left)):
                table = bindings.get(expr.id) if isinstance(expr, ast.Name) else _table(expr)
                if table and isinstance(expected, ast.List):
                    for row in expected.elts:
                        if not isinstance(row, ast.Dict) or not 1 <= len(row.keys) <= 64:
                            continue
                        shape = {k.value: type(v.value).__name__ for k, v in zip(row.keys, row.values)
                                 if isinstance(k, ast.Constant) and isinstance(k.value, str)
                                 and re.fullmatch(r"[A-Za-z_]\w{0,79}", k.value)
                                 and isinstance(v, ast.Constant) and type(v.value) in (str, float, int, bytes, bool)}
                        if len(shape) == len(row.keys):
                            yield table, shape, row.lineno


def _trees(root, files, tests):
    for file in files:
        path = source_path(root, file, allow_tests=tests)
        try:
            if path:
                text = path.read_text(errors="replace")
                if not tests or ".rows" in text:
                    yield file, ast.parse(text)
        except (SyntaxError, OSError, ValueError, RecursionError):
            continue


def support(root: Path, inv: dict) -> None:
    from .discover import list_files
    sites = {(s["file"], s["line"], s["sink"]): s for s in inv["call_sites"]
             if (s.get("access_method") or {}).get("library", "").replace("-", "_") == "sqlite_utils"
             and s.get("sink") in ("insert", "insert_all", "upsert", "upsert_all")}
    if not sites:
        return
    targets = []
    for file, tree in _trees(root, sorted({f for f, _, _ in sites}), False):
        for call in ast.walk(tree):
            if (not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute)
                    or not isinstance(call.func.value, ast.Subscript) or len(call.args) != 1
                    or not isinstance(call.args[0], ast.Name)):
                continue
            site = sites.get((file, call.func.end_lineno, call.func.attr))
            table = call.func.value.slice
            if not site or not isinstance(table, ast.Constant) or not isinstance(table.value, str):
                continue
            generated = {kw.value.value for kw in call.keywords if kw.arg == "hash_id" and isinstance(kw.value, ast.Constant)}
            if not set(site.get("sample_columns", {})) - generated:
                targets.append((site, table.value, generated))
    if not targets:
        return
    shapes = {}
    files = sorted(f for f in list_files(root) if f.endswith(".py") and is_test_path(f))[:64]
    for file, tree in _trees(root, files, True):
        for name, cols, line in _assertions(tree):
            shapes.setdefault(name, {})[tuple(sorted(cols.items()))] = f"{file}:{line}"
    for site, name, generated in targets:
        if len(shapes.get(name, {})) != 1:
            continue
        row, source = next(iter(shapes[name].items()))
        sample = {k: v for k, v in row if k not in generated}
        if sample:
            site.update(sample_columns=sample, sample_source=source)
