"""ClickHouse row structs as partial table definitions ("columns from code"): Go structs with `ch:"col"` tags (clickhouse-go)
and Rust structs deriving `clickhouse::Row`, linked to the one table the statements near their use insert into (a struct
a SELECT reads into is a result shape, often aggregates, never taken for the table's columns).

Only for a table no DDL of the repository defines. The columns and types are the struct's; the sort key is not known, so
the definition is labelled schema_source "code_columns" and the usage inference completes it like any partial definition.
"""

from __future__ import annotations

import re

from .schema import Table

GO_STRUCT = re.compile(r"\btype\s+(\w+)\s+struct\s*\{", re.M)
GO_FIELD = re.compile(r"^\s*\w+\s+([\w.\[\]*]+(?:\[[\w.]+\][\w.*]+)?)\s+`[^`]*\bch:\"([^\",]+)[^`]*`", re.M)
RS_STRUCT = re.compile(r"#\[derive\([^)]*\bRow\b[^)]*\)\]\s*(?:#\[[^\]]*\]\s*)*(?:pub(?:\([^)]*\))?\s+)?struct\s+(\w+)\s*(?:<[^>]*>)?\s*\{")
RS_FIELD = re.compile(r"((?:#\[[^\]]*\]\s*)*)(?:pub(?:\([^)]*\))?\s+)?(\w+)\s*:\s*([^,\n]+?)\s*,?\s*(?://[^\n]*)?$", re.M)
TABLE_USE = re.compile(r"\bINSERT\s+INTO\s+[`\"]?(?:\w+\.)?([A-Za-z_]\w*)[`\"]?|\.insert(?:::<[^>]*>)?\(\s*\"([A-Za-z_]\w*)\"", re.I)

GO_TYPES = {"string": "String", "int64": "Int64", "int32": "Int32", "int16": "Int16", "int8": "Int8", "int": "Int64",
            "uint64": "UInt64", "uint32": "UInt32", "uint16": "UInt16", "uint8": "UInt8", "uint": "UInt64", "byte": "UInt8",
            "float64": "Float64", "float32": "Float32", "bool": "Bool", "time.Time": "DateTime64(3)", "uuid.UUID": "UUID",
            "json.RawMessage": "String"}
RS_TYPES = {"String": "String", "&str": "String", "i64": "Int64", "i32": "Int32", "i16": "Int16", "i8": "Int8",
            "u64": "UInt64", "u32": "UInt32", "u16": "UInt16", "u8": "UInt8", "f64": "Float64", "f32": "Float32",
            "bool": "Bool", "OffsetDateTime": "DateTime64(3)", "DateTime": "DateTime64(3)", "Uuid": "UUID", "Date": "Date"}
NEAR_LINES = 40


def _go_type(t: str) -> str:
    if t.startswith("*"):
        return f"Nullable({_go_type(t[1:])})"
    if t.startswith("[]") and t != "[]byte":
        return f"Array({_go_type(t[2:])})"
    m = re.fullmatch(r"map\[([\w.]+)\]([\w.*\[\]]+)", t)
    if m:
        return f"Map({_go_type(m.group(1))}, {_go_type(m.group(2))})"
    return GO_TYPES.get(t, "String")


def _rs_type(t: str) -> str:
    t = re.sub(r"\s+", "", t).split("::")[-1] if "<" not in t else re.sub(r"\s+", "", t)
    m = re.fullmatch(r"(?:[\w:]*::)?(Option|Vec)<(.+)>", t)
    if m:
        inner = _rs_type(m.group(2))
        return f"Nullable({inner})" if m.group(1) == "Option" else f"Array({inner})"
    return RS_TYPES.get(t.split("::")[-1], "String")


def _body(text: str, start: int) -> str:
    depth, i = 1, start
    while i < len(text) and depth:
        depth += (text[i] == "{") - (text[i] == "}")
        i += 1
    return text[start: i - 1]


def _linked(text: str, struct: str, own_start: int, own_end: int) -> str | None:
    """The one table the INSERTs within NEAR_LINES lines of the struct's uses write; None when none or several."""
    lines = text.split("\n")
    names: set[str] = set()
    for m in re.finditer(rf"\b{re.escape(struct)}\b", text):
        if own_start <= m.start() < own_end:
            continue
        at = text.count("\n", 0, m.start())
        near = "\n".join(lines[max(0, at - NEAR_LINES): at + NEAR_LINES])
        for u in TABLE_USE.finditer(near):
            names.add((u.group(1) or u.group(2)).lower())
    names -= {"select", "where", "system", "numbers", "values"}
    return next(iter(names)) if len(names) == 1 else None


def find_tables(rel: str, text: str) -> list[Table]:
    out: list[Table] = []
    at = lambda i: f"{rel}:{text.count(chr(10), 0, i) + 1}"     # noqa: E731
    if rel.endswith(".go") and 'ch:"' in text:
        for s in GO_STRUCT.finditer(text):
            body = _body(text, s.end())
            cols = [{"name": f.group(2), "type": _go_type(f.group(1))} for f in GO_FIELD.finditer(body) if f.group(2) != "-"]
            name = _linked(text, s.group(1), s.start(), s.end() + len(body)) if cols else None
            if name:
                out.append(Table(name=name, engine="MergeTree", columns=cols, defined_at=[at(s.start())], name_basis="struct",
                                 schema_source="code_columns"))
    if rel.endswith(".rs") and "Row" in text:
        for s in RS_STRUCT.finditer(text):
            body = _body(text, s.end())
            cols = []
            for f in RS_FIELD.finditer(body):
                if re.search(r"serde\(\s*skip", f.group(1)):
                    continue
                ren = re.search(r"rename\s*=\s*\"([^\"]+)\"", f.group(1))
                cols.append({"name": ren.group(1) if ren else f.group(2), "type": _rs_type(f.group(3))})
            name = _linked(text, s.group(1), s.start(), s.end() + len(body)) if cols else None
            if name:
                out.append(Table(name=name, engine="MergeTree", columns=cols, defined_at=[at(s.start())], name_basis="struct",
                                 schema_source="code_columns"))
    return out
