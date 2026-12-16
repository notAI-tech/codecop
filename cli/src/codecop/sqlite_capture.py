"""Replay representative sqlite-utils calls without importing the project or copying its data.

Only reviewed calls and explicit table declarations supply shapes. For a variable-width row we
use the base dictionary, a source-backed sample, or a column order backed by CREATE.
This captures one branch. Unknown identifiers, SQL conversions and dynamic options stay unresolved.
"""
from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from . import access_review, file_roles
from .discover.orm_py import dotted
from .reconstruction_check import source_path


def _name(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]{0,127}", value):
        raise ValueError
    return value


def _types(node):
    if not isinstance(node, ast.Dict) or len(node.keys) > 128 or not all(
        isinstance(v, ast.Name) and v.id in {"int", "str", "float", "bytes", "bool"} for v in node.values
    ):
        raise ValueError
    return {_name(ast.literal_eval(k)): v.id for k, v in zip(node.keys, node.values)}


def _option(key, node):
    if key == "columns":
        return _types(node)
    value = ast.literal_eval(node)
    if key == "batch_size" and type(value) is int and value > 0:
        return 1  # a representative batch contains one row
    if key in {"ignore", "replace", "alter", "strict", "if_not_exists"} and type(value) is bool:
        return value
    if key in {"pk", "hash_id"} and isinstance(value, str):
        return _name(value)
    if key in {"pk", "column_order", "foreign_keys", "not_null", "hash_id_columns"} and isinstance(value, (tuple, list)):
        if len(value) <= 128:
            return [[_name(c) for c in v] if key == "foreign_keys" and isinstance(v, (list, tuple))
                    and len(v) in (2, 3) else _name(v) for v in value]
    raise ValueError


def _type(node, assignments):
    if isinstance(node, ast.Name):
        node = assignments.get(node.id, node)
    if isinstance(node, ast.Constant) and isinstance(node.value, (bytes, int, float, bool)):
        return type(node.value).__name__
    if isinstance(node, ast.Call):
        fn = dotted(node.func)
        if fn in ("bytes", "int", "float", "bool"):
            return fn
        if fn in ("base64.b64decode", "bytes.fromhex"):
            return "bytes"
    return "str"


def _columns(arg, prior, method, options, sample):
    """Read the unconditionally present keys, including literal loops filling a row."""
    assigns = {st.targets[0].id: st.value for st in prior if isinstance(st, ast.Assign)
               and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name)}
    node = assigns.get(arg.id, arg) if isinstance(arg, ast.Name) else arg
    if method == "create":
        return _types(node)
    if method.endswith("_all") and isinstance(node, (ast.Tuple, ast.List)) and not node.elts:
        appended = [n for st in prior for n in ast.walk(st) if isinstance(n, ast.Call) and isinstance(arg, ast.Name)
                    and dotted(n.func) == arg.id + ".append" and len(n.args) == 1]
        if len(appended) == 1:
            node = arg = appended[0].args[0]
        elif sample:
            node = arg
    if method.endswith("_all") and isinstance(node, (ast.Tuple, ast.List, ast.ListComp, ast.GeneratorExp)):
        if isinstance(node, (ast.Tuple, ast.List)):
            if len(node.elts) != 1:
                raise ValueError
            node = node.elts[0]
        else:
            node = node.elt
        arg = node
    if not isinstance(node, ast.Dict) or None in node.keys:
        if isinstance(sample, dict) and sample and all(t in {"str", "int", "float", "bytes", "bool"} for t in sample.values()):
            return {_name(k): t for k, t in sample.items()}
        if options.get("column_order") and not isinstance(node, ast.Dict):
            return {k: "declared" for k in options["column_order"]}
        raise ValueError
    keys = [_name(ast.literal_eval(k)) for k in node.keys]
    cols = {k: _type(v, assigns) for k, v in zip(keys, node.values)}
    if isinstance(arg, ast.Name):
        for st in prior:
            if st.lineno <= node.lineno:
                continue
            loop = isinstance(st, ast.For)
            for child in st.body if loop else [st]:
                if isinstance(child, ast.Expr) and isinstance(child.value, ast.Call) and (
                        dotted(child.value.func) or "").startswith(arg.id + "."):
                    raise ValueError  # a mutation of the base dictionary
                if not isinstance(child, ast.Assign) or len(child.targets) != 1:
                    continue
                target = child.targets[0]
                if not isinstance(target, ast.Subscript) or dotted(target.value) != arg.id:
                    continue
                if loop and isinstance(st.target, ast.Name) and dotted(target.slice) == st.target.id:
                    names = _option("column_order", st.iter)
                else:
                    names = [_name(ast.literal_eval(target.slice))]
                cols.update(dict.fromkeys(names, _type(child.value, assigns)))
    return cols


def _plans(tree, file, sites):
    nodes = list(ast.walk(tree))
    imports = {a.asname or a.name for n in nodes if isinstance(n, ast.Import)
               for a in n.names if a.name == "sqlite_utils"}
    constructors = {name + ".Database" for name in imports}
    constructors.update(a.asname or a.name for n in nodes if isinstance(n, ast.ImportFrom)
                        and n.module == "sqlite_utils" for a in n.names if a.name == "Database")
    parents = {child: node for node in nodes for child in ast.iter_child_nodes(node)}

    def scope(node):
        while not isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef)):
            node = parents[node]
        return node

    # A call in a helper can attest its own handle. A bare create() needs a constructor
    # in that scope or one passed directly to the helper.
    handles = {(scope(n), dotted(n.targets[0])) for n in nodes if isinstance(n, ast.Assign)
               and isinstance(n.value, ast.Call) and dotted(n.value.func) in constructors}
    helpers = {fn.name: fn for fn in tree.body if isinstance(fn, ast.FunctionDef)}
    for node in nodes:
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Subscript):
            if (file, node.func.end_lineno, node.func.attr) in sites:
                handles.add((scope(node), dotted(node.func.value.value)))
        fn = helpers.get(dotted(node.func))
        if fn:
            for arg, param in zip(node.args, fn.args.args):
                if dotted(arg) and (scope(node), dotted(arg)) in handles:
                    handles.add((fn, param.arg))
    for call in nodes:
        if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute) or len(call.args) != 1:
            continue
        method, receiver = call.func.attr, call.func.value
        if method not in ("create", "insert", "upsert", "insert_all", "upsert_all", "get") or not isinstance(receiver, ast.Subscript):
            continue
        line = call.func.end_lineno
        site = sites.get((file, line, method))
        if method == "create":
            if not dotted(receiver.value) or (scope(call), dotted(receiver.value)) not in handles:
                continue
        elif not site or site["access_method"]["operation"] != ("read" if method == "get" else "write"):
            continue
        prior = [st for st in scope(call).body if st.lineno < call.lineno]
        table = None
        try:
            table = _name(ast.literal_eval(receiver.slice))
            if table.lower().startswith("sqlite_"):
                continue
            opts = {}
            for kw in call.keywords:
                value = kw.value
                if isinstance(value, ast.Name):
                    # Only resolve an immutable literal binding, with no intervening uses.
                    touched = [n for st in prior for n in ast.walk(st) if isinstance(n, ast.Name) and n.id == value.id]
                    if len(touched) == 1 and isinstance(parents[touched[0]], ast.Assign):
                        value = parents[touched[0]].value
                opts[kw.arg] = _option(kw.arg, value)
            arg = call.args[0]
            if method == "get":
                cols = {}
                if opts or isinstance(arg, ast.Starred):
                    continue
                arity = len(arg.elts) if isinstance(arg, (ast.Tuple, ast.List)) else 1
            else:
                cols = _columns(arg, prior, method, opts, site and site.get("sample_columns"))
                generated = opts.get("hash_id", "id" if opts.get("hash_id_columns") else None)
                if generated and method != "create":
                    cols.pop(generated, None)
                if not cols or len(cols) > 128:
                    continue
                arity = 0
            yield (table, method, cols, opts, arity), f"{file}:{line}", site and site["id"]
        except (ValueError, TypeError, SyntaxError, RecursionError):
            if method == "create" and table:
                # Do not let an implicit insert schema replace an unresolved declaration.
                yield (table, method, {}, {}, 0), f"{file}:{line}", None


def capture(root: Path, inv: dict) -> tuple[dict[str, tuple[str, str]], dict[str, str | list[str]]]:
    """Return table -> (CREATE, source citation), site id -> statement or ordered upsert pair."""
    review = inv.get("access_review", {})
    drivers = set(inv.get("engine_evidence", {}).get("sqlite", {}).get("import", {}).get("examples", []))
    drivers.update(review.get("drivers", {}).get("sqlite", []))
    excluded = file_roles.tests(inv)
    drivers = {f for f in drivers if f.endswith(".py")} - excluded
    if not drivers:
        return {}, {}
    sites = {(s["file"], s["line"], s["sink"]): s for s in inv.get("call_sites", [])
             if s.get("engine") == "sqlite" and s.get("role") != "test" and not s.get("is_test")
             and s.get("access_method", {}).get("library", "").replace("-", "_") == "sqlite_utils"
             and s["access_method"]["driver_file"] in drivers}
    plans = []
    imported = set()
    for file in sorted(drivers) + sorted({f for f, _, _ in sites} - drivers):
        if file in excluded or not access_review.eligible(file):
            continue
        path = source_path(root, file)
        if not path:
            continue
        try:
            text = path.read_text(errors="replace")
            expected = review.get("hashes", {}).get(file)
            if expected and hashlib.sha256(text.encode()).hexdigest()[:24] != expected:
                return {}, {}
            if file in drivers and "sqlite_utils" not in text and not sites:
                continue
            tree = ast.parse(text)
            if file in drivers and any(
                (isinstance(n, ast.Import) and any(a.name == "sqlite_utils" for a in n.names))
                or (isinstance(n, ast.ImportFrom) and not n.level and n.module in ("sqlite_utils", "sqlite_utils.db"))
                for n in ast.walk(tree)
            ):
                imported.add(file)
            plans.extend(_plans(tree, file, sites))
        except (OSError, SyntaxError, ValueError, RecursionError):
            continue
    if not plans or len(plans) > 512 or any(s["access_method"]["driver_file"] not in imported for s in sites.values()):
        return {}, {}
    try:
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run(
                [sys.executable, "-I", str(Path(__file__).with_name("_sqlite_trace.py").resolve())],
                cwd=tmp, env={"HOME": tmp}, input=json.dumps([p for p, _, _ in plans]),
                capture_output=True, text=True, check=True, timeout=8,
            )
        ddl, sql = json.loads(result.stdout)
        return ({name: (statement, plans[index][1]) for name, (statement, index) in ddl.items()},
                {plans[int(i)][2]: statement for i, statement in sql.items()})
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}, {}
