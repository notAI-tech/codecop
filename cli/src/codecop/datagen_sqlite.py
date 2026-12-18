"""Turn a data profile into SQLite INSERT statements.

Same profile format as datagen.py and datagen_postgres.py (kinds, null_fraction, pinned, fixtures), SQLite's dialect.
Generation is set-based: one

    INSERT OR IGNORE INTO t (cols) WITH RECURSIVE codecop_n(number) AS (...) SELECT ... FROM codecop_n

per batch. The row index is called `number`, as on the other engines, so an `expr` column and a fixture mean the same
thing everywhere.

Values are a pure function of the row number: every "random" draw is `codecop_hash(number, seed)`, a function the
sandbox registers on its connection (engines/sqlite.py, FUNCTIONS), so two runs of the same profile load the same data.
SQLite has no hash function of its own, and its integer arithmetic turns to floating point on overflow, so the mixing is
done there rather than in SQL.

What SQLite does differently, and how the generator covers it:
  - A column's declared type only gives it an affinity (INTEGER, REAL, TEXT, BLOB, NUMERIC). Nothing is CAST to the
    declared type: CAST(x AS DATETIME) is a NUMERIC cast that turns '2026-11-29 10:00:00' into 2026. The column's
    affinity converts what is inserted, as it does for the application's own writes.
  - Time: a column with INTEGER affinity holds epoch seconds; any other holds 'YYYY-MM-DD HH:MM:SS' text, what
    CURRENT_TIMESTAMP writes. The clock is the instant the sandbox was started (`clock`), not the time of each batch.
  - A boolean is 0 or 1.
  - A NOT NULL column with no default has no implicit value: such a column the profile leaves out gets a neutral value
    of its affinity, and a generator that gives NULL there falls back to it.
  - INSERT OR IGNORE drops a row that breaks a primary key or a unique index, as ON CONFLICT DO NOTHING does on
    PostgreSQL; the loaded row count says how many were kept.
  - An INTEGER PRIMARY KEY (the rowid) is written only when the profile describes it; left out, SQLite numbers the rows.
"""

from __future__ import annotations

import math
import re

from . import sizes, sqlite_lookups, sqlite_state
from .datagen import FIXTURE_SLOTS, REALISM, ProfileError, constrained


def affinity(declared: str) -> str:
    """SQLite's rules (datatype3.html, 3.1): the first that matches of INT, CHAR/CLOB/TEXT, BLOB or none, REAL/FLOA/DOUB."""
    t = (declared or "").upper()
    if "INT" in t:
        return "INTEGER"
    if "CHAR" in t or "CLOB" in t or "TEXT" in t:
        return "TEXT"
    if "BLOB" in t or not t.strip():
        return "BLOB"
    if "REAL" in t or "FLOA" in t or "DOUB" in t:
        return "REAL"
    return "NUMERIC"


def is_boolean(declared: str) -> bool:
    return bool(re.match(r"^\s*BOOL", declared or "", re.I))


def is_time(declared: str) -> bool:
    return bool(re.search(r"DATE|TIME", declared or "", re.I))


def quote(value) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def literal(value, declared: str) -> str:
    """A profile value as SQLite writes it for a column of this declared type."""
    if value is None or (isinstance(value, str) and value.upper() == "NULL"):
        return "NULL"
    aff = affinity(declared)
    text = str(value)
    if isinstance(value, bool) or (is_boolean(declared) and text.lower() in ("true", "false", "t", "f")):
        truthy = value if isinstance(value, bool) else text.lower() in ("true", "t")
        return "1" if truthy else "0"
    if aff in ("INTEGER", "REAL", "NUMERIC") and re.fullmatch(r"-?\d+(\.\d+)?([eE][-+]?\d+)?", text):
        return text
    if isinstance(value, (dict, list)):
        import json
        return quote(json.dumps(value))
    return quote(value)


class _Seeds:
    def __init__(self, start: int):
        self.n = start

    def next(self) -> int:
        self.n += 1
        return self.n


def _hash(seed: int) -> str:
    return f"codecop_hash(number, {seed})"


def _uniform(seed: int) -> str:
    return f"codecop_u(number, {seed})"


def _index(spec: dict, seeds: _Seeds, distinct: int) -> str:
    """An integer in [0, distinct): uniform, or skewed so that low numbers are far more common."""
    distinct = max(int(distinct), 1)
    if spec.get("distribution", "uniform") == "skewed" and distinct > 1:
        return f"codecop_skewed(number, {seeds.next()}, {distinct})"
    return f"({_hash(seeds.next())} % {distinct})"


def _from_index(idx: str, declared: str, prefix: str) -> str:
    if re.match(r"^\s*UUID", declared or "", re.I):
        return f"('00000000-0000-4000-8000-' || printf('%012d', {idx}))"
    if affinity(declared) in ("INTEGER", "REAL", "NUMERIC") and not is_time(declared):
        return f"({idx})"
    return f"({quote(prefix)} || ({idx}))"


def _time(u: str, seconds: int, declared: str, clock: int) -> str:
    offset = f"CAST({u} * {seconds} AS INTEGER)"
    if affinity(declared) == "INTEGER":
        return f"({clock} - {offset})"                       # epoch seconds
    return f"datetime({clock} - {offset}, 'unixepoch')"


def default_expr(declared: str, clock: int) -> str:
    """A neutral value for a NOT NULL column the profile does not describe."""
    aff = affinity(declared)
    if is_time(declared) and aff != "INTEGER":
        return f"datetime({clock}, 'unixepoch')"
    if re.match(r"^\s*UUID", declared or "", re.I):
        return "('00000000-0000-4000-8000-' || printf('%012d', number))"
    if aff in ("INTEGER", "NUMERIC") or is_boolean(declared):
        return "0"
    if aff == "REAL":
        return "0.0"
    if aff == "BLOB" and (declared or "").strip():
        return "X''"
    return "''"


def required_expr(declared: str, info: dict, clock: int) -> str:
    """What a NOT NULL column gets when its generator gives NULL: its own default when it has one, else a neutral value."""
    default = (info.get("default") or "").strip()
    if default and not re.search(r"\b(?:random|randomblob)\s*\(", default, re.I):
        return f"({default})" if not re.match(r"^CURRENT_(?:TIMESTAMP|DATE|TIME)$", default, re.I) else default_expr("DATETIME", clock)
    return default_expr(declared, clock)


def column_expr(col: dict, declared: str, seeds: _Seeds, clock: int, realism: tuple = REALISM,
                scale: str = "", index: str = "number") -> str:
    col = constrained(col, declared)
    kind = col.get("kind", "")
    name = col.get("name", "?")
    if kind == "unique":
        expr = _from_index(index, declared, col.get("prefix") or f"{name}_")
    elif kind == "key":
        if not col.get("distinct"):
            raise ProfileError(f"{name}: kind 'key' needs 'distinct'")
        expr = _from_index(_index(col, seeds, col["distinct"]), declared, col.get("prefix") or f"{name}_")
    elif kind == "categorical":
        values = col.get("values") or []
        if not values:
            raise ProfileError(f"{name}: kind 'categorical' needs 'values'")
        total = sum(float(v.get("weight", 1)) for v in values) or 1.0
        u, acc, arms = _uniform(seeds.next()), 0.0, []
        for v in values[:-1]:
            acc += float(v.get("weight", 1)) / total
            arms.append(f"WHEN {u} < {acc:.6f} THEN {literal(v['value'], declared)}")
        last = literal(values[-1]["value"], declared)
        expr = f"(CASE {' '.join(arms)} ELSE {last} END)" if arms else last
    elif kind in ("int", "float"):
        lo, hi = float(col.get("min", 0)), float(col.get("max", 1000))
        span = max(hi - lo, 1.0)
        u = _uniform(seeds.next())
        if col.get("distribution") == "skewed":
            u = f"({u} * {u} * {u} * {u})"
        expr = f"({lo!r} + {u} * {span!r})"
        if kind == "int":
            expr = f"CAST({expr} AS INTEGER)"
    elif kind == "timestamp":
        seconds = max(int(float(col.get("days_back", 30)) * 86400), 1)
        u = _uniform(seeds.next())
        if col.get("distribution") == "skewed":
            u = f"({u} * {u})"
        expr = _time(u, seconds, declared, clock)
    elif kind == "text":
        model = sizes.size_model(col) if "sizes" in realism else None
        if model is None:
            length = str(max(int(col.get("avg_len", 40)), 1))
        elif "content" not in realism or model["sigma"] <= 0:
            length = str(max(int(round(model["mean"] if "content" not in realism else model["median"])), 1))
        else:
            length = (f"codecop_length(number, {seeds.next()}, {model['median']:.2f}, {model['sigma']:.4f}, {scale or 1}, "
                      f"{sizes.Z_CAP}, {sizes.MAX_VALUE_BYTES})")
        m = re.search(r"\((\d+)\)", declared or "")
        if m and affinity(declared) == "TEXT":
            length = f"min({length}, {m.group(1)})"
        expr = f"codecop_text(number, {seeds.next()}, {length})"
    elif kind == "constant":
        expr = literal(col.get("value"), declared)
    elif kind == "expr":
        if not col.get("sql"):
            raise ProfileError(f"{name}: kind 'expr' needs 'sql'")
        expr = f"({col['sql']})"
        if index != "number":  # remap only accepts a simple number +/- integer expression
            expr = re.sub(r"\bnumber\b", index, expr, flags=re.I)
    else:
        raise ProfileError(f"{name}: unknown generator kind '{kind}'")

    pinned = [p for p in (col.get("pinned") or []) if float(p.get("share", 0)) > 0]
    if pinned:
        u, acc, arms = _uniform(seeds.next()), 0.0, []
        for p in pinned:
            acc += float(p["share"])
            arms.append(f"WHEN {u} < {acc:.6f} THEN {literal(p['value'], declared)}")
        expr = f"(CASE {' '.join(arms)} ELSE {expr} END)"
    nulls = float(col.get("null_fraction") or 0)
    if nulls > 0:
        expr = f"(CASE WHEN {_uniform(seeds.next())} < {nulls:.6f} THEN NULL ELSE {expr} END)"
    return expr


def _slot_of() -> str:
    return f"({_hash(7777)} % {FIXTURE_SLOTS})"


def _fixture_conditions(fixtures: list[dict], placed: dict[str, dict]) -> list[tuple[str, dict]]:
    """(condition, {column: value}) per fixture. The guaranteed rows are tested first, so they win over a hash slice."""
    sure, sliced = [], []
    for f in fixtures or []:
        slot = placed.get(str(f.get("id") or ""))
        values = {v["column"]: v["value"] for v in f.get("values") or [] if v.get("column")}
        if not slot or not values:
            continue
        own = min(max(int(f.get("min_rows") or 1), 1), slot["min_rows"])
        sure.append((f"(number >= {slot['offset']} AND number < {slot['offset'] + own})", values))
        share = min(max(float(f.get("share") or 0), 0.0), slot["width"])
        a, b = int(slot["start"] * FIXTURE_SLOTS), int((slot["start"] + share) * FIXTURE_SLOTS)
        if b > a:
            sliced.append((f"({_slot_of()} >= {a} AND {_slot_of()} < {b})", values))
    return sure + sliced


def _size_scale(name: str, fixtures: list[dict], placed: dict[str, dict]) -> str:
    arms = []
    for f in fixtures or []:
        factor = next((float(s.get("factor") or 0) for s in f.get("size_factors") or [] if s.get("column") == name), 0.0)
        slot = placed.get(str(f.get("id") or ""))
        if factor <= 0 or factor == 1 or not slot:
            continue
        own = min(max(int(f.get("min_rows") or 1), 1), slot["min_rows"])
        share = min(max(float(f.get("share") or 0), 0.0), slot["width"])
        a, b = int(slot["start"] * FIXTURE_SLOTS), int((slot["start"] + share) * FIXTURE_SLOTS)
        cond = f"(number >= {slot['offset']} AND number < {slot['offset'] + own})"
        if b > a:
            cond = f"({cond} OR ({_slot_of()} >= {a} AND {_slot_of()} < {b}))"
        arms.append(f"WHEN {cond} THEN {factor:.4f}")
    return f"(CASE {' '.join(arms)} ELSE 1 END)" if arms else ""


def _with_fixtures(expr: str, name: str, declared: str, conditions: list[tuple[str, dict]]) -> str:
    arms = [f"WHEN {cond} THEN {literal(None if values[name] == 'NULL' else values[name], declared)}"
            for cond, values in conditions if name in values]
    return f"(CASE {' '.join(arms)} ELSE {expr} END)" if arms else expr


UNIQUE_AS_IS = ("unique", "expr", "text", "timestamp", "float")


def series_columns(columns: list[dict], rows: int, existing: set[str], notes: list[str]) -> list[dict]:
    """Expose the whole load size even when the recursive series runs in batches."""
    from .engines.base import outside_quotes

    # Older profiles sometimes invented a name for the row series. Only
    # translate unfiltered extrema of its synthetic counter on missing sources.
    extent = re.compile(r"\(\s*SELECT\s+(MAX|MIN|COUNT)\s*\(\s*number\s*\)\s*"
                        r"([+-]\s*\d+)?\s+FROM\s+([a-z_]\w*)\s*\)", re.I)
    existing = {t.lower() for t in existing}
    result = []
    for col in columns:
        sql = col.get("sql")
        if col.get("kind") != "expr" or not sql:
            result.append(col)
            continue

        def replace(m):
            if m[3].lower() in existing:
                return m[0]
            value = {"max": rows - 1, "min": 0, "count": rows}[m[1].lower()]
            notes.append(f"{col['name']}: used the full {rows} generated rows for {m[1]}(number) "
                         f"in place of missing series {m[3]}")
            return f"({value}{m[2] or ''})"

        def expand(text):
            return re.sub(r"\bcodecop_total_rows\b", str(rows), extent.sub(replace, text), flags=re.I)

        result.append(dict(col, sql=outside_quotes(sql, expand)))
    return result


def insert_statements(table: str, rows: int, columns: list[dict], types: dict[str, str], *, clock: int, batches: int = 4,
                      max_batch: int = 500_000, fixtures: list[dict] | None = None, placed: dict[str, dict] | None = None,
                      meta: dict[str, dict] | None = None, relations: list[dict] | None = None,
                      realism: tuple = REALISM, notes: list[str] | None = None) -> list[str]:
    """INSERT statements that load `rows` rows in batches.

    `types`: column -> declared type, as PRAGMA table_xinfo reports it. `meta`: column -> {notnull, has_default, default,
    rowid, generated, unique_alone}. `clock`: the epoch second time columns count back from."""
    meta = meta or {}
    notes = notes if notes is not None else []
    fixtures, placed, assignments = sqlite_lookups.plan(rows, columns, meta, fixtures or [], placed or {}, notes)
    profiled = {c["name"] for c in columns}
    for rel in relations or []:
        for name, _ in rel["pairs"]:
            if name not in profiled:
                columns = [*columns, {"name": name, "kind": "unique"}]
                profiled.add(name)
    # An omitted rowid is normally assigned by SQLite. Give it the same sequence explicitly
    # if a lookup needs a particular id. A repeated neutral default also violates UNIQUE.
    columns = list(columns)
    for name, info in meta.items():
        if name in profiled or not info.get("unique_alone") or info.get("generated"):
            continue
        if info.get("rowid") and name in assignments:
            columns.append({"name": name, "kind": "expr", "sql": "number + 1"})
            profiled.add(name)
        elif info.get("notnull") and not info.get("rowid") and not info.get("has_default"):
            columns.append({"name": name, "kind": "unique"})
            profiled.add(name)
    writable = {n for n in types if not meta.get(n, {}).get("generated") and (not meta.get(n, {}).get("rowid") or n in profiled)}
    known, indexes = [], {}
    for c in columns:
        if c["name"] not in writable:
            continue
        info = meta.get(c["name"], {})
        if info.get("unique_alone") and c.get("kind") not in UNIQUE_AS_IS:
            notes.append(f"{c['name']}: unique on its own, so every row gets its own value (the profile said {c.get('kind')})")
            c = {k: v for k, v in c.items() if k not in ("distinct", "distribution", "values", "value", "min", "max")} | {"kind": "unique"}
        if info.get("unique_alone"):
            # Non-null pins are point fixtures now. SQLite permits many NULLs in a unique index.
            c = {**c, "pinned": [p for p in c.get("pinned") or [] if literal(p.get("value"), types[c["name"]]) == "NULL"]}
            if info.get("notnull") or info.get("rowid"):
                c.update(null_fraction=0, pinned=[])
            name = c["name"]
            numeric = affinity(types[name]) in ("INTEGER", "REAL", "NUMERIC") and not is_time(types[name])
            indexes[name] = sqlite_lookups.remap(c, numeric, assignments.get(name, {}), rows)
        known.append(c)
    if not known:
        raise ProfileError(f"{table}: none of the profiled columns exist in the table")
    conditions = _fixture_conditions(fixtures or [], placed or {})
    named = {c["name"] for c in known}
    extra = sorted({n for _, values in conditions for n in values if n in writable and n not in named})
    needed = sorted(n for n in writable if n not in named and n not in extra
                    and meta.get(n, {}).get("notnull") and not meta.get(n, {}).get("has_default") and not meta.get(n, {}).get("rowid"))

    def finish(expr: str, name: str) -> str:
        if meta.get(name, {}).get("notnull"):
            return f"COALESCE({expr}, {required_expr(types[name], meta[name], clock)})"
        return expr

    batches = max(batches, math.ceil(rows / max(max_batch, 1)), 1)
    size = math.ceil(rows / batches)
    out, offset = [], 0
    while offset < rows:
        n = min(size, rows - offset)
        seeds = _Seeds(1000)          # the same seeds in every batch: a column's shape does not depend on the batch
        exprs = []
        for c in known:
            t = types[c["name"]]
            scale = _size_scale(c["name"], fixtures or [], placed or {})
            base = column_expr(c, t, seeds, clock, realism, scale, indexes.get(c["name"]) or "number")
            value = _with_fixtures(base, c["name"], t, conditions)
            exprs.append(f"{finish(value, c['name'])} AS {ident(c['name'])}")
        for name in extra:
            info = meta.get(name, {})
            fallback = required_expr(types[name], info, clock) if info.get("notnull") else "NULL"
            exprs.append(f"{_with_fixtures(fallback, name, types[name], conditions)} AS {ident(name)}")
        exprs += [f"{required_expr(types[name], meta.get(name, {}), clock)} AS {ident(name)}" for name in needed]
        names = [c["name"] for c in known] + extra + needed
        cols = ", ".join(ident(x) for x in names)
        series = (f"WITH RECURSIVE codecop_n(number) AS (SELECT {offset} UNION ALL SELECT number + 1 FROM codecop_n "
                  f"WHERE number < {offset + n - 1})")
        source = sqlite_state.project(exprs, names, relations, {c["name"]: c for c in known}) if relations else f"SELECT {', '.join(exprs)} FROM codecop_n"
        out.append(f"INSERT OR IGNORE INTO {ident(table)} ({cols}) {series} {source}")
        offset += n
    return out
