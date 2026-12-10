"""Turn a data profile into generating requests for the MongoDB sandbox (engines/mongodb.py, mongo_harness.js).

Same profile format as datagen.py and datagen_sqlite.py (kinds, null_fraction, pinned, fixtures, sizes); the
documents are made inside the sandbox's mongosh session from the document number and a seed, as the SQL engines make
rows from `number`, so the same profile loads the same documents. A "statement" here is one JSON request:

    {"op": "fill", "coll": <collection>, "start": <first number>, "n": <documents>, "columns": [...], "fixtures": [...]}

A column name is a field path: `a.b` builds a nested object; `tags[]` an array of values and `items[].sku` an array of
objects, each array's length a function of the document number up to `array_max` (an assumption, said in the
table's notes). `_id`, when no column describes it, is an ObjectId made from the document number, so a reference
generated as a key into another collection's numbers names a real document of it. A relation (relations.py) takes
its values from the parent's loaded keys instead (the harness holds them, `relmap`).
"""

from __future__ import annotations

import json
import math

from . import sizes
from .datagen import FIXTURE_SLOTS, REALISM, ProfileError, constrained

KINDS = ("unique", "key", "categorical", "int", "float", "timestamp", "text", "constant")
ARRAY_MAX = 4           # the most elements a generated array holds (setting: [bench] mongo_array_max)


def _column(col: dict, declared: str, seed: int, realism: tuple) -> dict:
    col = constrained(col, declared)
    kind = col.get("kind", "")
    name = col.get("name", "?")
    if kind == "expr":
        raise ProfileError(f"{name}: kind 'expr' is SQL and has no MongoDB form")
    if kind not in KINDS:
        raise ProfileError(f"{name}: unknown generator kind '{kind}'")
    if kind == "key" and not col.get("distinct"):
        raise ProfileError(f"{name}: kind 'key' needs 'distinct'")
    if kind == "categorical" and not col.get("values"):
        raise ProfileError(f"{name}: kind 'categorical' needs 'values'")
    out = {"name": name, "type": declared, "kind": kind, "seed": seed}
    for k in ("distinct", "distribution", "values", "min", "max", "days_back", "value", "null_fraction", "pinned"):
        if col.get(k) is not None:
            out[k] = col[k]
    if kind == "unique" or kind == "key":
        out["prefix"] = col.get("prefix") or f"{name.replace('[]', '').split('.')[-1]}_"
    if kind == "text":
        model = sizes.size_model(col) if "sizes" in realism else None
        out["len"] = max(int(round(model["median"])) if model else int(col.get("avg_len") or 40), 1)
    return out


def fixture_conditions(fixtures: list[dict], placed: dict[str, dict]) -> list[dict]:
    """The fixtures as the harness reads them: a range of document numbers (the guaranteed documents) first, then a
    slice of the hash space, each with its values."""
    sure, sliced = [], []
    for f in fixtures or []:
        slot = placed.get(str(f.get("id") or ""))
        values = {v["column"]: v["value"] for v in f.get("values") or [] if v.get("column")}
        if not slot or not values:
            continue
        own = min(max(int(f.get("min_rows") or 1), 1), slot["min_rows"])
        sure.append({"lo": slot["offset"], "hi": slot["offset"] + own, "values": values})
        share = min(max(float(f.get("share") or 0), 0.0), slot["width"])
        a, b = int(slot["start"] * FIXTURE_SLOTS), int((slot["start"] + share) * FIXTURE_SLOTS)
        if b > a:
            sliced.append({"slots": FIXTURE_SLOTS, "a": a, "b": b, "values": values})
    return sure + sliced


def insert_statements(coll: str, rows: int, columns: list[dict], types: dict[str, str], *, clock_ms: int, batches: int = 4,
                      max_batch: int = 200_000, fixtures: list[dict] | None = None, placed: dict[str, dict] | None = None,
                      relations: list[dict] | None = None, realism: tuple = REALISM, array_max: int = ARRAY_MAX,
                      notes: list[str] | None = None) -> list[str]:
    """Fill requests that load `rows` documents in batches. `types`: field path -> its declared type (Mongoose's
    words); a profiled column the definition does not name is generated as a string, and said."""
    notes = notes if notes is not None else []
    rel = {p["column"]: p for p in relations or []}
    cols = []
    for i, c in enumerate(columns):
        declared = types.get(c["name"])
        if declared is None:
            declared = "String"
            notes.append(f"{c['name']}: not a field of the definition; generated as a string")
        spec = _column(c, declared, 1000 + i, realism)
        if c["name"] in rel:
            spec["rel"] = rel[c["name"]]["id"]
        cols.append(spec)
    if not cols:
        raise ProfileError(f"{coll}: no profiled field to generate")
    if any("[]" in c["name"] for c in cols) and array_max:
        notes.append(f"array lengths are assumed: 0 to {array_max} elements a document")
    conditions = fixture_conditions(fixtures or [], placed or {})
    batches = max(batches, math.ceil(rows / max(max_batch, 1)), 1)
    size = math.ceil(rows / batches) if rows else 0
    out, offset = [], 0
    while offset < rows:
        n = min(size, rows - offset)
        out.append(json.dumps({"op": "fill", "coll": coll, "start": offset, "n": n, "columns": cols, "fixtures": conditions,
                               "clock": clock_ms, "array_max": array_max}, default=str))
        offset += n
    return out


MONGOOSE_KIND = {"string": "text", "number": "int", "date": "timestamp", "boolean": "categorical", "objectid": "key",
                 "decimal128": "float", "mixed": "text", "buffer": "text", "map": "text", "uuid": "unique", "bigint": "int"}


def schema_profile(definition: dict, rows: int, basis: str = "schema only, no agent", equal: dict[str, list] | None = None,
                   rows_per_value: int = 10) -> dict:
    """A profile from the collection's fields alone (no agent, no data): each field from its declared type, an enum as
    its values, a unique field distinct, a reference as a key over the parent's documents. `equal`: field -> the literal
    values the code's filters compare it with; such a field is a skewed key (`rows_per_value` documents a value on
    average) and holds those literals. Labelled as such."""
    equal = equal or {}
    spec = definition_spec(definition)
    unique = {f for ix in spec.get("indexes") or [] if ix.get("unique") and len(ix.get("columns") or []) == 1 for f in ix["columns"]}
    cols = []
    for f in spec.get("fields") or []:
        name, typ = f["name"], str(f.get("type") or "String")
        if name == "_id" and typ.lower() in ("objectid", ""):
            continue
        base = typ.lower().removesuffix("[]")
        kind = MONGOOSE_KIND.get(base, "text")
        col = {"name": name, "kind": kind, "source": "schema", "confidence": "low"}
        if name in equal and not f.get("enum") and base not in ("boolean", "date"):
            lits = [str(v) for v in equal[name] if isinstance(v, (str, int, float)) and not isinstance(v, bool)][:12]
            col.update(kind="key", distinct=max(rows // max(rows_per_value, 1), 1), distribution="skewed")
            if lits:
                col["pinned"] = [{"value": v, "share": round(0.2 / len(lits), 4)} for v in lits]
        elif f.get("enum"):
            col.update(kind="categorical", values=[{"value": str(v)} for v in f["enum"]])
        elif base == "boolean":
            col["values"] = [{"value": "true"}, {"value": "false"}]
        elif name in unique or base == "uuid":
            col["kind"] = "unique"
        elif base == "objectid":
            col["distinct"] = max(min(rows // 10, 100_000), 1)
        elif base == "string":
            col["avg_len"] = int(f.get("maxlength") or 24)
        elif base == "number":
            col.update(min=0, max=1_000_000)
        elif base == "date":
            col["days_back"] = 365
        cols.append(col)
    return {"name": definition["name"], "rows": rows, "rows_basis": basis, "rows_confidence": "low", "columns": cols, "fixtures": []}


def definition_spec(definition: dict) -> dict:
    """The `create_sql` of a MongoDB table definition: {"create": name, "fields": [...], "indexes": [...]} as JSON."""
    text = definition.get("create_sql") or ""
    try:
        spec = json.loads(text) if isinstance(text, str) else dict(text)
    except ValueError as e:
        raise ProfileError(f"{definition.get('name')}: the definition is not MongoDB JSON ({e})") from e
    if not isinstance(spec, dict):
        raise ProfileError(f"{definition.get('name')}: the definition is not a JSON object")
    return spec
