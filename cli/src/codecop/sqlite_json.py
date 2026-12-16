"""Keep generated SQLite input valid for columns the application reads as JSON."""

from __future__ import annotations

import json
import re
from functools import lru_cache

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope


@lru_cache(maxsize=128)
def _inputs(sql: str) -> tuple:
    result = []
    try:
        # SQLGlot treats the digits of SQLite's ?NNN as an unexpected second token.
        # We only need column ownership here, not bind positions or literal values.
        for scope in traverse_scope(sqlglot.parse_one(re.sub(r"\?\d+", "?", sql), read="sqlite")):
            for col in scope.columns:
                fn = col.parent
                if isinstance(fn, exp.Anonymous) and fn.name.upper() in ("JSON_EACH", "JSON_TREE", "JSON_TYPE", "JSON_ARRAY_LENGTH"):
                    if not fn.expressions or fn.expressions[0] is not col:
                        continue
                elif fn.key not in {"jsonextract", "jsonextractscalar", "jsontype"} or fn.this is not col:
                    continue
                owner = scope.sources.get(col.table) if col.table else (
                    next(iter(scope.sources.values())) if len(scope.sources) == 1 else None)
                if isinstance(owner, exp.Table) and isinstance(owner.this, exp.Identifier):
                    result.append((owner.name.lower(), col.name.lower(), isinstance(fn, exp.Anonymous)
                                   and fn.name.upper() in ("JSON_EACH", "JSON_ARRAY_LENGTH") and len(fn.expressions) == 1))
    except (sqlglot.errors.SqlglotError, IndexError, TypeError, ValueError, RecursionError, AttributeError):
        return ()
    return tuple(result)


def columns(inventory: dict, table: str) -> dict[str, bool]:
    """Input column -> needs an array sample. Table functions' output fields belong to another scope."""
    out = {}
    for site in (inventory or {}).get("call_sites") or []:
        if site.get("engine") != "sqlite" or site.get("is_test") or site.get("role") == "test":
            continue
        if table not in {t.split(".")[-1].strip('"`[]').lower() for t in site.get("tables") or []}:
            continue
        sql = site.get("sql") or ""
        if len(sql) > 65536 or "«" in sql or not re.search(r"\bjson_(?:each|tree|extract|type|array_length)\s*\(", sql, re.I):
            continue
        for owner, name, iterated in _inputs(sql):
            if owner == table:
                out[name] = iterated or out.get(name, False)
    return out


def samples(literals: list[str], iterated: bool) -> list[dict]:
    values = []
    for word in literals:
        try:
            if isinstance(json.loads(word), (dict, list)):
                values.append(word)
        except (ValueError, RecursionError):
            continue
    values.extend(["[]", "[{}]"] if iterated else ["{}"])
    return [{"value": v, "weight": 1} for v in dict.fromkeys(values)]


def iterator_parameters(sql: str) -> set[str]:
    """The JSON document argument of json_each/tree, never the optional path or text literals."""
    if not re.search(r"\bjson_(?:each|tree)\s*\(", sql, re.I):
        return set()
    try:
        tree = sqlglot.parse_one(sql, read="sqlite")
        return {fn.expressions[0].name for fn in tree.find_all(exp.Anonymous)
                if fn.name.upper() in ("JSON_EACH", "JSON_TREE") and fn.expressions
                and isinstance(fn.expressions[0], exp.Placeholder)}
    except (sqlglot.errors.SqlglotError, IndexError, TypeError, ValueError, RecursionError, AttributeError):
        return set()
