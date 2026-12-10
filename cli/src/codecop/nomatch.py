"""A lookup that can stop at its first matching row, measured also where it matches nothing.

A statement from code is run with values put on a few generated rows, so that it returns rows. When it can stop early
(`LIMIT`, `FETCH FIRST`, `EXISTS (...)`: a `findFirst`, a `.first()`, an existence check) and its filter column has no
usable index, a sequential scan meets one of those rows after a few dozen and stops: the statement reads as cheap. The
run where no row matches (a key not seen yet, often the common case in production, and the case the code is checking
for) reads the whole table, and was never measured.

`worse_run` measures that run: each equality parameter in turn given a value no generated row holds (one key missing,
the others found, as a production run for an unknown key is). The worst run that returns nothing and reads more than
the matched run, and more than the engine's floor, is returned; the statement is then judged on it, its variants
measured on both runs, sameness shown on the matched one (bench.bench_candidate, advisor_bench.run_table, through
bench.combined_verdict). An indexed lookup reads next to nothing on a missing key, so it stays as it was.

MongoDB: a `find` with a limit (a `findOne`) whose filter compares a field with a run-time value; that value is given
one no generated document holds (the others are bound from a drawn document, as always) and documents plus index keys
examined decide.
"""

from __future__ import annotations

import re

from .engines.base import outside_quotes

EARLY = re.compile(r"\bLIMIT\b|\bFETCH\s+(?:FIRST|NEXT)\b|\bEXISTS\s*\(", re.I)
LOOKUP_OPS = ("=", "==", "eq")
ABSENT_INT = 1_000_000_007        # generated keys are not negative: minus this, minus the value, is held by no row


def can_stop_early(sql: str) -> bool:
    found = []
    outside_quotes(sql or "", lambda part: found.append(bool(EARLY.search(part))) or part)
    return any(found)


def absent(value):
    """A value of the same shape that no generated row holds; None when there is none to give (a boolean, an array)."""
    from .fidelity import successor
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return -abs(value) - ABSENT_INT
    if isinstance(value, float):
        return -abs(value) - ABSENT_INT
    text = str(value)
    if text[:1] in "{[(":
        return None
    if re.fullmatch(r"-?\d+", text):
        return str(-abs(int(text)) - ABSENT_INT)
    return successor(text)


def missing_sets(params: dict, ops: dict) -> list[tuple[str, dict]]:
    """(parameter, the parameters with only it missing), one per equality parameter that can be given a missing value."""
    out = []
    for name, value in (params or {}).items():
        if str(ops.get(name) or "") not in LOOKUP_OPS:
            continue
        new = absent(value)
        if new is not None and new != value:
            out.append((name, {**params, name: new}))
    return out


MONGO_MARK = re.compile(r"^«([^«»]*)»$")
MONGO_ABSENT = "codecop:no-match"       # a string: no generated document holds it (ids are ObjectIds, keys carry a prefix)


def mongo_lookups(sql: str) -> list[str]:
    """The run-time equality values of a MongoDB `find` with a limit (a `findOne`, `.limit(n)`): the names a no-match
    run gives a missing value. Bound in the sandbox from a drawn document otherwise (mongo_harness.js)."""
    import json
    try:
        cmd = json.loads(sql)
    except ValueError:
        return []
    if not isinstance(cmd, dict) or not isinstance(cmd.get("find"), str) or not cmd.get("limit") or not isinstance(cmd.get("filter"), dict):
        return []
    out = []
    for k, v in cmd["filter"].items():
        v = v.get("$eq") if isinstance(v, dict) and set(v) == {"$eq"} else v
        m = MONGO_MARK.match(v) if isinstance(v, str) and not k.startswith("$") else None
        if m:
            out.append(m.group(1))
    return out


def _mongo_worse_run(sb, sql: str, base, runs: int) -> dict | None:
    """worse_run for MongoDB: documents and index keys examined decide, as they do in bench.verdict."""
    examined = lambda m: int(m.read_rows or 0) + int(getattr(m, "keys_examined", 0) or 0)     # noqa: E731
    best = None
    for name in mongo_lookups(sql):
        values = {name: MONGO_ABSENT}
        m = sb.measure(sql, values, runs)
        if not m.ok or m.result_rows != 0 or examined(m) <= examined(base):
            continue
        if best is None or examined(m) > examined(best["measurement"]):
            best = {"params": values, "measurement": m, "missing": name}
    floor_rows = int(getattr(sb, "floor_rows", 0) or 0)
    if best is None or (floor_rows and examined(best["measurement"]) <= floor_rows):
        return None
    return best


def worse_run(sb, sql: str, params: dict, ops: dict, base, runs: int) -> dict | None:
    """{params, measurement, missing} of the run where nothing matches, when it reads more than `base` and more than
    the floor (sb.floor_bytes, sb.floor_rows); None otherwise, or when the statement cannot stop early."""
    if base is None or not base.ok or base.result_rows <= 0:
        return None
    if getattr(sb, "engine", "") == "mongodb":
        return _mongo_worse_run(sb, sql, base, runs)
    if not ops or not can_stop_early(sql):
        return None
    floor_bytes, floor_rows = int(getattr(sb, "floor_bytes", 0) or 0), int(getattr(sb, "floor_rows", 0) or 0)
    best = None
    for name, values in missing_sets(params, ops):
        m = sb.measure(sql, values, runs)
        # more read on either measure: an index walked from end to end (its second column filtered) fetches no heap
        # row yet touches every index page; on PostgreSQL the pages are what it pays for
        if not m.ok or m.result_rows != 0 or not (m.read_bytes > base.read_bytes or m.read_rows > base.read_rows):
            continue
        if best is None or (m.read_bytes, m.read_rows) > (best["measurement"].read_bytes, best["measurement"].read_rows):
            best = {"params": values, "measurement": m, "missing": name}
    if best is None:
        return None
    m = best["measurement"]
    if floor_bytes and m.read_bytes <= floor_bytes and m.read_rows <= floor_rows:
        return None         # cheap where nothing matches too
    return best


def evidence(miss: dict, matched) -> dict:
    """What the record says of the two runs."""
    m = miss["measurement"]
    return {"missing_parameter": miss["missing"],
            "matched_run": {"read_rows": matched.read_rows, "read_bytes": matched.read_bytes, "result_rows": matched.result_rows},
            "no_match_run": {"read_rows": m.read_rows, "read_bytes": m.read_bytes, "result_rows": m.result_rows}}
