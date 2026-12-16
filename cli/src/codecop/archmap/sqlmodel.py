"""SQLModel writes observed in handlers, without inventing SQL for dynamic payloads."""

from __future__ import annotations

import ast
from collections import defaultdict


def writes(inv: dict, src):
    models = {}
    for table in inv.get("tables") or []:
        if table.get("test_only"):
            continue
        for at in table.get("defined_at") or []:
            path, _, line = at.rpartition(":")
            if path.endswith(".py") and line.isdigit() and path in src.files:
                models.setdefault(path, {})[int(line)] = table["name"]
    names = defaultdict(set)
    for path, lines in models.items():
        text = "\n".join(src.lines(path))
        if "SQLModel" not in text and "sqlmodel" not in text:
            continue
        try:
            body = ast.parse(text).body
        except (SyntaxError, ValueError, RecursionError):
            continue
        for cls in body:
            if isinstance(cls, ast.ClassDef) and cls.lineno in lines and any(
                k.arg == "table" and isinstance(k.value, ast.Constant) and k.value.value is True for k in cls.keywords
            ):
                names[cls.name].add(lines[cls.lineno])
    if not names:
        return
    handlers = defaultdict(lambda: defaultdict(list))
    for e in inv.get("entry_points") or []:
        if e["kind"] == "http" and e["file"].endswith(".py") and e["file"] in src.files:
            handlers[e["file"]][e["line"]].append(e)
    for path, entries in handlers.items():
        text = "\n".join(src.lines(path))
        if ".add(" not in text:
            continue
        try:
            body = ast.parse(text).body
        except (SyntaxError, ValueError, RecursionError):
            continue
        for fn in body:
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and fn.lineno in entries:
                for line, table, op in _committed(fn, names):
                    yield {"file": path, "line": line, "tables": [table], "writes": [table],
                           "statement": op, "origins": entries[fn.lineno]}


def _committed(fn, names):
    # Follow straight-line bindings only. A get followed by add alone is not a write.
    values, pending = {}, {}
    for stmt in fn.body:
        if isinstance(stmt, (ast.Return, ast.Raise)):
            break
        if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    values.pop(target.id, None)
            if len(targets) != 1 or not isinstance(targets[0], ast.Name):
                continue
            call = stmt.value
            if isinstance(call, ast.Await):
                call = call.value
            if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
                continue
            owner, method = call.func.value, call.func.attr
            if not isinstance(owner, ast.Name):
                continue
            if method == "model_validate":
                model, session = owner.id, None
            elif method == "get" and call.args and isinstance(call.args[0], ast.Name):
                model, session = call.args[0].id, owner.id
            else:
                continue
            if len(names.get(model, ())) == 1:
                values[targets[0].id] = (next(iter(names[model])), session, False)
        elif isinstance(stmt, ast.Expr):
            call = stmt.value.value if isinstance(stmt.value, ast.Await) else stmt.value
            if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute) or not isinstance(call.func.value, ast.Name):
                continue
            obj, method = call.func.value.id, call.func.attr
            if method == "sqlmodel_update" and obj in values:
                table, session, _ = values[obj]
                values[obj] = (table, session, True)
            elif method == "add" and call.args and isinstance(call.args[0], ast.Name) and call.args[0].id in values:
                table, session, changed = values[call.args[0].id]
                if session is None or (changed and session == obj):
                    pending.setdefault(obj, []).append((stmt.lineno, table, "update" if session else "insert"))
            elif method in ("rollback", "commit"):
                items = pending.pop(obj, [])
                if method == "commit":
                    yield from items
        else:
            for n in ast.walk(stmt):
                if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
                    values.pop(n.id, None)
                if isinstance(n, ast.Attribute) and n.attr in ("rollback", "commit"):
                    pending.clear()
