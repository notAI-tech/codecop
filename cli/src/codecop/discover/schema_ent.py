"""Tables from ent's generated migration schema (`ent/migrate/schema.go`).

ent writes the whole schema it creates as Go values: a `[]*schema.Column` per table and a `*schema.Table` that names
the table, its primary key and its indexes by position in that column list. No CREATE TABLE text exists anywhere in
such a repository (ent's `client.Schema.Create` builds the tables at start-up), so without this file the tables of an
ent project are known only from the statements that read them.

Column types are given as ent's PostgreSQL dialect creates them (entgo.io/ent/dialect/sql/schema/postgres.go); a
column's own `SchemaType` for postgres wins."""

from __future__ import annotations

import re

from .schema import Table

COLUMNS = re.compile(r"^\s*(\w+)Columns\s*=\s*\[\]\*schema\.Column\{\s*$", re.M)
TABLE = re.compile(r"^\s*(\w+)Table\s*=\s*&schema\.Table\{\s*$", re.M)
FIELD = re.compile(r"(\w+):\s*(\"(?:[^\"\\]|\\.)*\"|[^,{}]+(?:\{[^{}]*\})?)")
COLUMN_REF = re.compile(r"(\w+)Columns\[(\d+)\]")
# ent's PostgreSQL types for its field types (the ones ent's postgres driver writes)
PG_TYPES = {"TypeBool": "boolean", "TypeTime": "timestamptz", "TypeJSON": "jsonb", "TypeUUID": "uuid", "TypeBytes": "bytea",
            "TypeEnum": "varchar", "TypeString": "varchar", "TypeOther": "text", "TypeInt8": "smallint", "TypeInt16": "smallint",
            "TypeInt32": "integer", "TypeInt": "bigint", "TypeInt64": "bigint", "TypeUint8": "smallint", "TypeUint16": "integer",
            "TypeUint32": "bigint", "TypeUint": "bigint", "TypeUint64": "bigint", "TypeFloat32": "real", "TypeFloat64": "double precision"}


def is_ent_schema(rel: str, text: str) -> bool:
    return rel.endswith(".go") and "entgo.io/ent/dialect/sql/schema" in text and "[]*schema.Column{" in text


def _block(text: str, start: int) -> str:
    """The text between the brace that opens at or after `start` and the one that closes it."""
    i = text.index("{", start)
    depth, j, quote = 0, i, ""
    while j < len(text):
        c = text[j]
        if quote:
            if c == "\\":
                j += 1
            elif c == quote:
                quote = ""
        elif c in "\"`":
            quote = c
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return text[i + 1:j]
        j += 1
    return text[i + 1:]


def _items(body: str) -> list[str]:
    """The top-level `{...}` elements of a composite literal's body."""
    out, depth, start, quote = [], 0, -1, ""
    for i, c in enumerate(body):
        if quote:
            if c == quote and body[i - 1] != "\\":
                quote = ""
            continue
        if c in "\"`":
            quote = c
        elif c == "{":
            if depth == 0:
                start = i + 1
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0 and start >= 0:
                out.append(body[start:i])
    return out


def _string(value: str) -> str:
    value = value.strip()
    if value.startswith('"') and value.endswith('"'):
        return bytes(value[1:-1], "utf-8").decode("unicode_escape")
    return value


def _pg_type(fields: dict[str, str]) -> str:
    schema_type = re.search(r"dialect\.Postgres:\s*\"([^\"]+)\"", fields.get("SchemaType", ""))
    if schema_type:
        return schema_type.group(1)
    kind = fields.get("Type", "").strip().rsplit(".", 1)[-1]
    out = PG_TYPES.get(kind, "text")
    size = fields.get("Size", "").strip()
    if kind == "TypeString" and size.isdigit() and int(size) < 2147483647 and int(size) != 65535 and int(size) <= 10485760:
        out = f"varchar({size})"
    return out


def find_tables(rel: str, text: str) -> list[Table]:
    columns: dict[str, list[dict]] = {}
    for m in COLUMNS.finditer(text):
        cols = []
        for item in _items(_block(text, m.end() - 1)):
            fields = {k: v for k, v in FIELD.findall(item)}
            if "Name" not in fields:
                continue
            col = {"name": _string(fields["Name"]), "type": _pg_type(fields)}
            if fields.get("Nullable", "").strip() == "true":
                col["nullable"] = True
            if fields.get("Unique", "").strip() == "true":
                col["unique"] = True
            cols.append(col)
        columns[m.group(1)] = cols
    out = []
    for m in TABLE.finditer(text):
        body = _block(text, m.end() - 1)
        name = re.search(r"\bName:\s*\"([^\"]+)\"", body)
        cols_of = re.search(r"\bColumns:\s*(\w+)Columns\b", body)
        if not name or not cols_of or cols_of.group(1) not in columns:
            continue
        cols = columns[cols_of.group(1)]

        def names(refs: str) -> list[str]:
            got = []
            for prefix, n in COLUMN_REF.findall(refs):
                if prefix == cols_of.group(1) and int(n) < len(cols):
                    got.append(cols[int(n)]["name"])
            return got
        pk = re.search(r"\bPrimaryKey:\s*\[\]\*schema\.Column\{([^}]*)\}", body)
        indexes = []
        at = body.find("Indexes:")
        if at >= 0:
            for item in _items(_block(body, at)):
                iname = re.search(r"\bName:\s*\"([^\"]+)\"", item)
                icols = re.search(r"\bColumns:\s*\[\]\*schema\.Column\{([^}]*)\}", item)
                if not iname or not icols:
                    continue
                where = re.search(r"\bWhere:\s*(\"(?:[^\"\\]|\\.)*\")", item)
                indexes.append({"name": iname.group(1), "columns": names(icols.group(1)),
                                "unique": bool(re.search(r"\bUnique:\s*true", item)),
                                **({"where": _string(where.group(1))} if where else {})})
        for c in cols:
            if c.pop("unique", False):
                indexes.append({"name": f"{name.group(1)}_{c['name']}_key", "columns": [c["name"]], "unique": True})
            c.pop("nullable", None)
        line = text.count("\n", 0, m.start()) + 1
        out.append(Table(name=name.group(1), columns=[dict(c) for c in cols], defined_at=[f"{rel}:{line}"],
                         primary_key=", ".join(names(pk.group(1))) if pk else "", indexes=indexes, types_for="postgres"))
    return out
