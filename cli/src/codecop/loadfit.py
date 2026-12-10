"""A table whose load fails on one column's values is loaded again with that column generated from its type alone.

The data generators keep every value inside its column's type (datagen.value_fits, fit_value), but a profile can still
hold a value or an expression the server refuses (an agent's `expr` column, a type CodeCop reads only from text). One
such column used to fail the whole table, and every statement that reads the table became "could not be judged". Here
the failed load's error names the column (its name, or a value of its profile quoted in the message); that column, or
when the message names none every column whose profile carries values of its own (pinned, categorical, constant,
expression) on a column that is not plain text, is replaced by a generator chosen from the column's type alone, the
fixtures lose their values for it, and the table is loaded once more. What was replaced is recorded on the table's entry
(`degraded_columns`), so a measurement on it says which column holds made-up values.

The columns of the table's partition key (other than its time columns) get a few distinct values together
(PARTITION_KEY_DISTINCT, shared out by per_column) instead of one per row: a type-only UUID or text column is unique,
and a table partitioned by it got one partition, and one part, per row, which no index,
projection or key rebuild on it finishes in time. The schema-only profile (loopschema.schema_profile) does the same.
"""

from __future__ import annotations

import re

TEXTISH = re.compile(r"^(?:text|varchar|character varying|citext|string|name)\b", re.I)
_WRAP = re.compile(r"^(?:Nullable|LowCardinality)\((.*)\)$", re.S)
PARTITION_KEY_DISTINCT = 4    # setting partition_key_distinct under [bench]: generated combinations of a partition key
TIME_TYPE = re.compile(r"(?i)^(date|timestamp|datetime)")


def _base(t: str) -> str:
    t = (t or "").strip()
    while True:
        m = _WRAP.match(t)
        if not m:
            return t
        t = m.group(1).strip()


def partition_columns(create_sql: str, names) -> set[str]:
    """The columns a table's PARTITION BY names (inside expressions too: toYYYYMM(day), (tenant, day))."""
    from .apply.clickhouse import clause
    span = clause(create_sql or "", r"PARTITION\s+BY")
    if not span:
        return set()
    words = set(re.findall(r"[`\"]?(\w+)[`\"]?", create_sql[span[0]:span[1]]))
    return {n for n in names if n in words}


def per_column(keyed: int) -> int:
    """Distinct values for each of `keyed` generated partition-key columns: together about PARTITION_KEY_DISTINCT."""
    return max(int(max(int(PARTITION_KEY_DISTINCT), 1) ** (1.0 / max(keyed, 1)) + 1e-9), 1)


def type_only(col: dict, col_type: str, distinct: int | None = None) -> dict:
    """A generator for the column from its type alone: no pinned, listed or computed values of the profile.
    `distinct`: the column is in the table's partition key, so it gets this many values (per_column), not one per row."""
    bt = _base(col_type)
    low = bt.lower()
    keep = {k: col[k] for k in ("name", "null_fraction") if k in col}
    if distinct and not re.match(r"(?i)^(enum|bool)", bt) and not TIME_TYPE.match(bt) and not \
            low.startswith(("array(", "map(", "tuple(", "json", "nested(")):
        return {**keep, "kind": "key", "distinct": distinct}
    if low.startswith(("array(", "map(", "tuple(", "json", "nested(")) or low.endswith("[]") or low in ("json", "jsonb"):
        return {**keep, "kind": "text", "avg_len": 8}
    if re.match(r"(?i)^enum", bt):
        return {**keep, "kind": "key", "distinct": 1000}        # the generators draw an enum's own labels
    if low == "uuid":
        return {**keep, "kind": "unique"}
    if low in ("bool", "boolean"):
        return {**keep, "kind": "categorical", "values": [{"value": "false", "weight": 1}, {"value": "true", "weight": 1}]}
    if re.match(r"(?i)^(u?int\d*|smallint|integer|bigint|int[248]|serial|bigserial|smallserial|decimal|numeric|float|real|double)", bt):
        return {**keep, "kind": "int", "min": 0, "max": 100}
    if re.match(r"(?i)^(date|timestamp|datetime)", bt):
        return {**keep, "kind": "timestamp", "days_back": 30}
    n = re.search(r"\((\d+)\)\s*$", bt)
    return {**keep, "kind": "text", "avg_len": max(min(int(n.group(1)), 16), 1) if n else 16}


def _values_of(col: dict) -> list[str]:
    out = [str(p.get("value")) for p in col.get("pinned") or []]
    out += [str(v.get("value")) for v in col.get("values") or []]
    if col.get("kind") == "constant":
        out.append(str(col.get("value")))
    return [v for v in out if v and v != "None"]


def suspects(error: str, columns: list[dict], fixtures: list[dict] | None, types: dict[str, str]) -> list[str]:
    """The columns the failed load's error points at: named in it, or one of their profile or fixture values quoted in
    it (cut values too: PostgreSQL prints `CAST('true~g-00...`). None named: every column whose profile carries values
    of its own on a column that is not plain text."""
    text = str(error or "")
    low = text.lower()
    names = [c["name"] for c in columns if c.get("name") in types]
    # a name the message quotes, or writes after "column": a bare word (`type`, `name`) is a word of the message
    named = [n for n in names if re.search(rf"[\"'`]{re.escape(n.lower())}[\"'`]|\bcolumn\s+[\"'`]?{re.escape(n.lower())}(?![\w(])", low)]
    by_value: dict[str, set[str]] = {}
    for c in columns:
        for v in _values_of(c):
            by_value.setdefault(v, set()).add(c["name"])
    for f in fixtures or []:
        for v in f.get("values") or []:
            if v.get("column") in types:
                by_value.setdefault(str(v.get("value")), set()).add(v["column"])
    quoted = re.findall(r"[\"'`]([^\"'`]{1,200})[\"'`]", text)
    for q in quoted:
        q = q.rstrip(".")
        for v, cols in by_value.items():
            if len(q) >= 3 and (v == q or (len(q) >= 6 and v.startswith(q))):
                named += [n for n in cols if n not in named]
    if named:
        return [n for n in names if n in named]
    out = []
    for c in columns:
        t = types.get(c.get("name"))
        if not t or TEXTISH.match(_base(t)):
            continue
        if _values_of(c) or c.get("kind") == "expr" or any(
                v.get("column") == c["name"] for f in fixtures or [] for v in f.get("values") or []):
            out.append(c["name"])
    return out


def degrade(columns: list[dict], fixtures: list[dict] | None, names: list[str], types: dict[str, str],
            partition: set[str] | None = None) -> tuple[list[dict], list[dict], list[dict]]:
    """(columns, fixtures, what was replaced): `names` generated from their type alone, their fixture values dropped (a
    fixture left with no value is dropped too). `partition`: the table's partition-key columns (partition_columns)."""
    gone = set(names)
    partition = {n for n in partition or () if not TIME_TYPE.match(_base(types.get(n, "")))}
    cols, replaced = [], []
    for c in columns:
        if c.get("name") in gone:
            new = type_only(c, types.get(c["name"], ""), per_column(len(partition)) if c["name"] in partition else None)
            replaced.append({"column": c["name"], "type": types.get(c["name"], ""), "was": c.get("kind"), "now": new["kind"]})
            cols.append(new)
        else:
            cols.append(c)
    fx = []
    for f in fixtures or []:
        values = [v for v in f.get("values") or [] if v.get("column") not in gone]
        if values:
            fx.append({**f, "values": values})
    return cols, fx, replaced
