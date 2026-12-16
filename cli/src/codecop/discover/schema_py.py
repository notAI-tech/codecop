"""Read declarative database schemas expressed as Python values.

Only look at module-level declarations. A local Table in an upgrade routine often describes
an old layout, and merging its keys/indexes into the current schema changes query plans.
"""
from __future__ import annotations

import ast
import re
import warnings

from .orm_py import dotted
from .schema import Table


def _literal(node: ast.AST):
    if isinstance(node, ast.Constant) and isinstance(node.value, (str, int)):
        return node.value
    if isinstance(node, (ast.List, ast.Tuple)) and all(isinstance(x, ast.Constant) for x in node.elts):
        return [x.value for x in node.elts]
    raise ValueError


def _bind(call: ast.Call, params: tuple[str, ...]) -> dict:
    """Bind literal arguments. An unsupported option may change the table, so skip that declaration."""
    if len(call.args) > len(params):
        raise ValueError
    args = {k: _literal(v) for k, v in zip(params, call.args)}
    for kw in call.keywords:
        if kw.arg not in params or kw.arg in args:
            raise ValueError
        args[kw.arg] = _literal(kw.value)
    return args


def _name(value) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z_]\w*", value):
        raise ValueError
    return value


def _names(value) -> list[str]:
    names = [_name(v) for v in value] if isinstance(value, list) else [_name(value)]
    if len(set(names)) != len(names):
        raise ValueError
    return names


def _table(rel: str, node: ast.Subscript, aliases: dict[str, str]) -> Table | None:
    """Table(name, key=...)[Column(...), Index(...), ...]. Only emit complete literal declarations."""
    def kind(call: ast.AST) -> str:
        name = dotted(call.func) if isinstance(call, ast.Call) else None
        return aliases.get(name, name.rsplit(".", 1)[-1]) if name else ""

    if kind(node.value) != "Table":
        return None
    args = _bind(node.value, ("name", "key"))
    name = _name(args.get("name"))
    keys = _names(args.get("key", []))
    table = Table(name=name, defined_at=[f"{rel}:{node.lineno}"], name_basis="orm", schema_source="declaration")
    columns = set()
    auto = None
    for part in node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]:
        if kind(part) == "Column":
            opts = _bind(part, ("name", "type", "size", "key_size", "auto_increment"))
            col = _name(opts.get("name"))
            typ = opts.get("type", "text")
            if not isinstance(typ, str) or not re.fullmatch(r"[A-Za-z]+[0-9]*", typ) or col.lower() in columns:
                return None
            columns.add(col.lower())
            inc = opts.get("auto_increment", False)
            if not isinstance(inc, bool):
                return None
            if inc:
                if auto or keys and keys != [col]:
                    return None
                auto, keys, typ = col, [col], "integer"
            table.columns.append({"name": col, "type": {"int": "integer", "int64": "bigint"}.get(typ.lower(), typ)}
                                 | ({"default": True} if inc else {}))
        elif kind(part) == "Index":
            opts = _bind(part, ("columns", "unique"))
            names = _names(opts.get("columns"))
            unique = opts.get("unique", False)
            if not names or not isinstance(unique, bool):
                return None
            table.indexes.append({"name": f"{name}_{'_'.join(names)}_idx", "columns": names,
                                  "unique": unique, "at": f"{rel}:{part.lineno}"})
        else:
            return None
    indexed = [n for ix in table.indexes for n in ix["columns"]]
    if not columns or any(c.lower() not in columns for c in keys + indexed):
        return None
    # A composite key in this syntax enforces uniqueness without making the columns non-null.
    if len(keys) == 1:
        table.primary_key = keys[0]
    elif keys:
        table.indexes.append({"name": f"{name}_{'_'.join(keys)}_key", "columns": keys,
                              "unique": True, "at": table.defined_at[0]})
    return table


def find_tables(rel: str, text: str) -> list[Table]:
    if "Table" not in text or "Column" not in text or "[" not in text:
        return []
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            warnings.simplefilter("ignore", DeprecationWarning)
            tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError, OverflowError):
        return []
    aliases = {a.asname: a.name for st in tree.body if isinstance(st, ast.ImportFrom) for a in st.names if a.asname}
    out = []
    for st in tree.body:
        if not isinstance(st, (ast.Assign, ast.AnnAssign)) or st.value is None:
            continue
        values = st.value.elts if isinstance(st.value, (ast.List, ast.Tuple)) else [st.value]
        for value in values:
            if not isinstance(value, ast.Subscript):
                continue
            try:
                if table := _table(rel, value, aliases):
                    out.append(table)
            except ValueError:
                continue
    return out
