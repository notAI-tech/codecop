"""Place SQLite point lookups once, retaining a full population of control rows."""
from __future__ import annotations

import re


def _present(value) -> bool:
    return value is not None and str(value).upper() != "NULL"


def _source(col: dict, value, numeric: bool) -> int | None:
    """The row that already generates this key, for ordinary sequences and prefixed keys."""
    text = str(value)
    if col.get("kind") == "expr":
        match = re.fullmatch(r"number([+-]\d{1,18})?", re.sub(r"\s+", "", col.get("sql") or ""), re.I)
        if match and re.fullmatch(r"-?\d{1,18}", text):
            return int(text) - int(match[1] or 0)
    elif col.get("kind") == "unique":
        prefix = "" if numeric else col.get("prefix") or col["name"] + "_"
        if text.startswith(prefix) and re.fullmatch(r"0|[1-9]\d{0,17}", text[len(prefix):]):
            return int(text[len(prefix):])
    return None


def remap(col: dict, numeric: bool, assignments: dict, rows: int) -> str:
    """A sparse permutation of row numbers. Pinning id=1 on row 5 should move row 5's
    original id to the row that generated 1, including when the rows are in different batches."""
    taken = {i for dst, v in assignments.items() if dst < rows
             and (i := _source(col, v, numeric)) is not None and 0 <= i < rows}
    displaced = {dst for dst in assignments if dst < rows}
    moves = list(zip(sorted(taken - displaced), sorted(displaced - taken)))
    if not moves:
        return ""
    return "(CASE number " + " ".join(f"WHEN {i} THEN {j}" for i, j in moves) + " ELSE number END)"


def plan(rows: int, columns: list[dict], meta: dict, fixtures: list[dict], placed: dict,
         notes: list[str]) -> tuple[list[dict], dict, dict]:
    """A complete, non-null unique key identifies at most one row. Keep the other fixture
    values on that row too. Leave shared offsets alone unless a fixture would fall off the table."""
    keys = [(n,) for n, info in meta.items() if info.get("unique_alone")]
    keys += [key for info in meta.values() for key in info.get("compound_keys", [])]
    if not keys:
        return fixtures, placed, {}
    fixtures, placed = list(fixtures), dict(placed)
    for col in columns:
        name = col["name"]
        if not meta.get(name, {}).get("unique_alone"):
            continue
        for pin in col.get("pinned") or []:
            if _present(pin.get("value")) and float(pin.get("share") or 0) > 0:
                fid = f"__key_{name}_{len(fixtures)}"
                while fid in placed:
                    fid += "_"
                fixtures.append({"id": fid, "values": [{"column": name, "value": pin["value"]}]})
                placed[fid] = {"offset": rows, "min_rows": 1, "width": 0, "start": 0}

    requests = []
    for f in sorted(fixtures, key=lambda f: placed.get(str(f.get("id")), {}).get("offset", rows)):
        fid = str(f.get("id") or "")
        if fid not in placed:
            continue
        values = {v["column"]: v.get("value") for v in f.get("values") or [] if v.get("column") and _present(v.get("value"))}
        matches = [tuple((n, str(values[n])) for n in key) for key in keys if all(n in values for n in key)]
        count = 1 if matches else min(max(int(f.get("min_rows") or 1), 1), placed[fid]["min_rows"])
        requests.append((fid, f, values, matches, count))
    if not any(matches for _, _, _, matches, _ in requests):
        return fixtures, placed, {}
    compact = any(placed[fid]["offset"] + count > rows for fid, _, _, _, count in requests)
    cursor = 0
    out, slots, assigned, occupied = [], {}, {}, {}
    for i, (fid, f, values, matches, count) in enumerate(requests):
        slot = placed[fid]
        offset = slot["offset"]
        if compact:
            offset = cursor
            count = min(count, max(rows - cursor - (len(requests) - i - 1), 1))
        if matches:
            existing = {slots[m] for m in matches if m in slots}
            offset = next(iter(existing), offset)
            # Two queries may require incompatible values for a single row. Keep the
            # first, so an impossible second fixture cannot take its key away.
            previous = occupied.get(offset, {})
            if len(existing) > 1 or any(str(previous[k]) != str(values[k]) for k in previous.keys() & values.keys()):
                notes.append(f"{fid}: skipped a fixture conflicting with another lookup on the same unique key.")
                continue
            occupied[offset] = {**previous, **values}
            for m in matches:
                slots[m] = offset
                if len(m) == 1:
                    n = m[0][0]
                    assigned.setdefault(n, {})[offset] = values[n]
            f = {**f, "share": 0}
        cursor = max(cursor, offset + count)
        placed[fid] = {**slot, "offset": offset, "min_rows": count}
        out.append(f)
    notes.append("Each fixture specifying a complete non-null unique key targets one row.")
    if cursor > rows:
        notes.append("This table has fewer rows than required to place all fixtures.")
    return out, placed, assigned
