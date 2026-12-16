"""Table definitions assembled from how the code uses a table the repository never defines.

An analytics store is often written by another service: the repository only reads it (ClickHouse tables filled by an
ingest pipeline, owned by another team's migrations). With no pull and no agent, every statement over such a table
ended `table_not_pulled`, so a repository whose reads are mostly of that kind had most of its statements never
measured.

What the code itself says about such a table is enough to build one the sandbox can plan and measure:

  columns     every column a statement of the engine reads from it (sqlglot scopes: through aliases and subqueries;
              an unqualified column of a one-table scope is that table's) and every column an INSERT names
  types       from what each column stands beside, strongest first: a typed parameter (`col = {tenant:UUID}`,
              `col IN {ids:Array(String)}`), a cast of the value (`col = toUUID(?)`), a function only one type takes
              (`toDate(col)`, `has(col, x)`, `sum(col)`, `JSONExtractString(col, ..)`), a literal (`col = 3`,
              `col = 'x'`), the column's name (`created_at`); else String
  engine      ReplacingMergeTree when any statement reads it with FINAL, else MergeTree
  sort key    the columns most of its statements filter by equality (at least `min_key_share` of them), most common
              first, then the time column they most often filter by range: what the code's own reads suggest, a guess

Every definition is labelled (`inferred`, `from_usage`, `schema_only`, and a basis that says it was assembled from N
statements and the sort key is a guess): a finding on it is "assembled", never a claim about production's table.
Settings: `[baseline] usage_definitions` (on) and `usage_engines` (the engines it applies to: clickhouse, postgres, sqlite;
PostgreSQL guesses one index, SQLite guesses none).
Nothing here needs a database.
"""

from __future__ import annotations

import re
from collections import Counter

DEFAULTS = {"min_key_share": 0.5, "max_key_columns": 4}
_CACHE: dict[tuple, dict] = {}

TIME = "DateTime64(3)"
NUM = "Int64"
FLOAT = "Float64"
TEXT = "String"
BOOL = "Bool"
ARRAY = "Array(String)"
MAP = "Map(String, String)"
UUID = "UUID"

_OPS = r"(?:=|==|!=|<>|<=|>=|<|>)"
_TIME_FUNCS = (r"toDate|toDate32|toDateTime|toDateTime64|toStartOf\w+|toYYYYMM\w*|toUnixTimestamp\w*|toHour|toMinute|toDayOfWeek|"
               r"toDayOfMonth|toMonth|toYear|toWeek|toISOWeek|toRelative\w+|formatDateTime|dateTrunc|date_trunc|toTimeZone|"
               r"timeSlot|toMonday")
_NUM_AGG = r"sum|avg|sumIf|avgIf|quantile\w*|median\w*|stddev\w*|var\w*|sumState|avgState|sumMerge|avgMerge"
_ARRAY_FUNCS = r"has|hasAny|hasAll|arrayJoin|indexOf|arrayElement|arraySort|arrayDistinct|arrayStringConcat|arrayCount|arrayUniq|empty_array"
_TEXT_FUNCS = (r"JSONExtract\w*|JSONHas|JSONLength|JSONType|visitParam\w*|simpleJSON\w*|lower|upper|lowerUTF8|upperUTF8|trim\w*|"
               r"position\w*|startsWith|endsWith|match|extract|replace\w*|substring\w*|like|ilike|notLike|positionCaseInsensitive\w*|"
               r"splitByChar|splitByString|cutQueryString\w*|domain\w*|base64\w*|lengthUTF8")
NAME_TYPES = [
    (re.compile(r"(?:^|_)(?:at|time|timestamp|ts|datetime)$|^(?:timestamp|ts|time|created|updated|event_time)$", re.I), TIME),
    (re.compile(r"(?:^|_)date$|^day$", re.I), TIME),
    (re.compile(r"^(?:is|has|was|should|can)_", re.I), BOOL),
    (re.compile(r"(?:^|_)(?:count|total|ms|millis|seconds|secs|bytes|size|tokens|num|number|rank|score_int|attempts|retries|"
                r"duration|latency|offset|position|depth|revision|generation|seq|sequence)$", re.I), NUM),
    (re.compile(r"(?:^|_)(?:cost|amount|price|ratio|rate|score|usd|percent|pct|share|weight)$", re.I), FLOAT),
]


IDENTITY = (r"^id$", r"^(?:row|event|record|request|message|log|item)_id$", r"^uuid$", r"_uuid$", r"_id$", r"_key$", r"_hash$")


def settings_of(config: dict | None) -> dict:
    """`[baseline] usage_definitions` (bool) and `usage_engines` (a list or a comma-separated string)."""
    cfg = config or {}
    on = cfg.get("usage_definitions", True)
    engines = cfg.get("usage_engines", ["clickhouse", "postgres", "sqlite"])
    if isinstance(engines, str):
        engines = [e.strip() for e in engines.split(",") if e.strip()]
    return {"enabled": on if isinstance(on, bool) else True, "engines": [str(e) for e in engines or []], **DEFAULTS}


def applies(engine: str, config: dict | None) -> bool:
    s = settings_of(config)
    return bool(s["enabled"]) and engine in s["engines"]


def _bare(name: str) -> str:
    return re.sub(r"[`\"\[\]]", "", name or "").split(".")[-1].lower()


def _strip_wrappers(t: str) -> str:
    t = (t or "").strip()
    while True:
        m = re.fullmatch(r"(?:Nullable|LowCardinality)\((.*)\)", t, re.I)
        if not m:
            return t
        t = m.group(1).strip()


def _declared(t: str) -> str:
    """A parameter's declared type as a column type the sandbox builds (`Nullable(String)` -> String)."""
    t = _strip_wrappers(t)
    base = t.split("(")[0].lower().strip()
    if base.endswith("[]"):
        return ARRAY
    pg = {"timestamptz": TIME, "timestamp": TIME, "timestamp with time zone": TIME, "bigint": NUM, "int8": NUM, "integer": NUM,
          "int": NUM, "int4": NUM, "smallint": NUM, "numeric": FLOAT, "real": FLOAT, "double precision": FLOAT, "float8": FLOAT,
          "boolean": BOOL, "text": TEXT, "varchar": TEXT, "jsonb": "JSON", "json": "JSON"}
    if base in pg:
        return pg[base]
    if base in ("datetime", "datetime64", "date", "date32"):
        return TIME
    if base in ("uuid",):
        return UUID
    if re.fullmatch(r"u?int(?:8|16|32|64|128|256)", base):
        return t
    if base in ("float32", "float64", "decimal", "decimal32", "decimal64", "decimal128"):
        return FLOAT
    if base in ("bool", "boolean"):
        return BOOL
    if base in ("string", "fixedstring", "ipv4", "ipv6", "enum8", "enum16"):
        return TEXT
    if base.startswith(("array", "map", "tuple")):
        return t
    return TEXT


_R = r"(?<![\w.`\"])(?:[`\"]?\w+[`\"]?\.)?[`\"]?(?P<c>[A-Za-z_]\w*)[`\"]?(?![\w`\"(.])"
_P = r"\{\s*\w+\s*:\s*(?P<t>[^{}]+?)\s*\}"
# (pattern with the column in group `c`, strength, type or None: the declared type of group `t`)
HINTS = [(re.compile(p, f), s, t) for p, f, s, t in [
    (_R + rf"\s*{_OPS}\s*" + _P, 0, 5, None),
    (_P.replace("?P<t>", "?P<t>") + rf"\s*{_OPS}\s*" + _R, 0, 5, None),
    (_R + r"\s+(?:NOT\s+)?(?:GLOBAL\s+)?IN\s*\{\s*\w+\s*:\s*Array\((?P<t>.+?)\)\s*\}", re.I, 5, None),
    (r"\bhas\(\s*\{\s*\w+\s*:\s*Array\((?P<t>.+?)\)\s*\}\s*,\s*" + _R, re.I, 5, None),
    (_R + rf"\s*{_OPS}\s*(?:toUUID|toUUIDOrZero|toUUIDOrNull)\s*\(", re.I, 4, UUID),
    # PostgreSQL: the code's cast of the value it compares the column with (`col = $1::uuid`, `col = ANY($2::text[])`)
    (_R + rf"\s*{_OPS}\s*(?:ANY\s*\(\s*)?(?:\$\d+|\?|:\w+)\s*::\s*(?P<t>[a-z][a-z0-9_ ]*?(?:\[\])?)(?![\w\[])", 0, 5, None),
    (_R + rf"\s*{_OPS}\s*(?:now|now64|today|current_timestamp|current_date|yesterday|toDateTime\w*|parseDateTime\w*|fromUnixTimestamp\w*|toDate|"
     r"toStartOf\w+|subtractDays|subtractHours|addDays|addHours)\s*\(", re.I, 4, TIME),
    (_R + r"\s+BETWEEN\s+(?:now|toDateTime\w*|parseDateTime\w*|fromUnixTimestamp\w*|toDate)\s*\(", re.I, 4, TIME),
    (rf"\b(?:{_TIME_FUNCS})\s*\(\s*" + _R, 0, 3, TIME),
    (r"\b(?:dateDiff|date_diff|age)\s*\(\s*'[^']*'\s*,[^()]*?" + _R, 0, 3, TIME),
    (rf"\b(?:{_NUM_AGG})\s*\(\s*" + _R, 0, 3, FLOAT),
    (rf"\b(?:{_ARRAY_FUNCS})\s*\(\s*" + _R, 0, 3, ARRAY),
    (r"\barray\w+\s*\(\s*\w+\s*->[^()]*(?:\([^()]*\)[^()]*)*,\s*" + _R, 0, 3, ARRAY),
    (_R + r"\[\s*\d+\s*\]", 0, 3, ARRAY),
    (_R + r"\[\s*'", 0, 3, MAP),
    (r"\b(?:mapKeys|mapValues|mapContains)\s*\(\s*" + _R, 0, 3, MAP),
    (rf"\b(?:{_TEXT_FUNCS})\s*\(\s*" + _R, 0, 2, TEXT),
    (_R + r"\s+(?:NOT\s+)?I?LIKE\b", re.I, 2, TEXT),
    (_R + rf"\s*{_OPS}\s*-?\d+\.\d+(?![\w.'])", 0, 2, FLOAT),
    (_R + rf"\s*{_OPS}\s*-?\d+(?![\w.'])", 0, 2, NUM),
    (_R + r"\s*(?:=|!=|<>)\s*(?:true|false)\b", re.I, 2, BOOL),
    (_R + r"\s*(?:=|!=|<>|<=|>=|<|>)\s*'", 0, 1, TEXT),
    (_R + r"\s+(?:NOT\s+)?IN\s*\(\s*'", re.I, 1, TEXT),
]]
EQ = re.compile(_R + r"\s*(?:(?:=|==)(?!=)|\s(?:GLOBAL\s+)?IN\b)", re.I)
RANGE = re.compile(_R + r"\s*(?:(?:>=|<=|>|<)(?!>)|\sBETWEEN\b)", re.I)


def hints_of(sql: str) -> dict[str, list[tuple[int, str]]]:
    """column (lower case) -> (strength, type) for every hint the statement gives about a column's type: a column is
    known by its name alone here, whichever table it belongs to (the caller keeps only the table's own columns)."""
    out: dict[str, list[tuple[int, str]]] = {}
    for pat, strength, typ in HINTS:
        for m in pat.finditer(sql):
            out.setdefault(m.group("c").lower(), []).append((strength, typ or _declared(m.group("t"))))
    return out


def _type_of(col: str, hints: Counter) -> str:
    if hints:
        best = max(s for s, _ in hints)
        top = Counter({t: n for (s, t), n in hints.items() if s == best})
        return top.most_common(1)[0][0]
    for pat, t in NAME_TYPES:
        if pat.search(col):
            return t
    return TEXT


def columns_used(sql: str, engine: str) -> dict[str, dict[str, bool]] | None:
    """table (bare) -> {column: read as a JSON object (`col.path`)}, for the columns a statement reads: named through a
    table or its alias, or unqualified in a scope whose tables are all candidates (each of them is given it). A
    qualifier that is no table of the scope is a JSON column read by path (`payload.user.id`, ClickHouse's JSON type).
    None when the statement does not parse."""
    from sqlglot import exp
    from sqlglot.optimizer.scope import traverse_scope
    from .definitions import PSEUDO, _find_source, _in_settings, _parse
    if engine == "sqlite":
        from .typedparams import placeholders
        for bind in reversed(placeholders(sql)):
            sql = sql[:bind.start()] + "?" + sql[bind.end():]
    tree = _parse(sql, engine)
    if tree is None:
        return None
    try:
        scopes = traverse_scope(tree)
    except Exception:       # noqa: BLE001 - a statement the parser cannot scope says nothing here
        return None
    named = {a.alias.lower() for a in tree.find_all(exp.Alias) if a.alias}
    named |= {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
    named |= {t.alias_or_name.lower() for t in tree.find_all(exp.Table) if t.alias_or_name}
    for ta in tree.find_all(exp.TableAlias):
        named |= {c.name.lower() for c in ta.columns if getattr(c, "name", "")}
        if ta.name and not isinstance(ta.parent, exp.Table):
            named.add(ta.name.lower())
    for lam in tree.find_all(exp.Lambda):
        named |= {p.name.lower() for p in lam.expressions if getattr(p, "name", "")}
    out: dict[str, dict[str, bool]] = {}

    def add(tables, col: str, is_json: bool) -> None:
        for t in tables:
            cols = out.setdefault(_bare(t.name), {})
            cols[col] = cols.get(col, False) or is_json

    for scope in scopes:
        tables = [src for src in scope.sources.values() if isinstance(src, exp.Table)]
        derived = any(not isinstance(src, exp.Table) for src in scope.sources.values())
        for col in scope.columns:
            parts = [p.name for p in col.parts] if col.parts else [col.name]
            if not parts or not parts[-1] or isinstance(col.this, exp.Star) or _in_settings(col):
                continue
            if len(parts) > 1:
                src = _find_source(scope, parts[0])
                if src is not None:
                    if isinstance(src, exp.Table) and parts[1].lower() not in PSEUDO:
                        add([src], parts[1], len(parts) > 2)
                    continue
                if engine == "sqlite":
                    continue  # unknown qualifier, not a JSON path
                root = parts[0]
                if root.lower() in named or derived or not tables:
                    continue
                add(tables, root, True)        # `payload.user.id`: a JSON column read by path
                continue
            name = parts[0]
            if name.lower() in PSEUDO or name.lower() in named or derived or not tables:
                continue
            if engine == "sqlite" and (len(tables) != 1 or
                                       (col.this.args.get("quoted") and isinstance(col.parent, exp.Func))):
                continue  # assigning an ambiguous column to every table changes the join
            add(tables, name, False)
    return out


INSERT_COLS = re.compile(r"\bINSERT\s+INTO\s+(?:TABLE\s+)?([`\"\w.]+)\s*\(([^()]*)\)", re.I)
FINAL = re.compile(r"(?<![\w'])FINAL\b(?!\s*\()", re.I)
# `INSERT INTO t ... ON CONFLICT (a, b)`: PostgreSQL and SQLite refuse the statement unless a unique index or constraint
# on exactly those columns exists, so the code itself proves that key (a target with a WHERE is a partial one: left out)
CONFLICT = re.compile(r"\bINSERT\s+INTO\s+(?:TABLE\s+)?([`\"\w.]+).*?\bON\s+CONFLICT\s*\(([^()]*)\)(?!\s*WHERE\b)", re.I | re.S)


def _index(inventory: dict, engine: str) -> dict:
    """bare table -> {columns: {col: Counter(hints)}, statements, final, eq: Counter, rng: Counter, files, name}; built
    once per inventory and engine."""
    key = (id(inventory), engine, len((inventory or {}).get("call_sites") or []))
    got = _CACHE.get(key)
    if got is not None:
        return got
    tables: dict[str, dict] = {}
    memo: dict[str, object] = {}
    for s in (inventory or {}).get("call_sites") or []:
        sql = s.get("sql") or ""
        if (s.get("engine") or "") != engine or not sql.strip() or s.get("is_test") or s.get("role") == "test" or "«" in sql:
            continue
        if s.get("statement") not in ("select", "insert", "update", "delete", "other", "unknown"):
            continue
        if engine == "sqlite" and ";" in sql.strip().rstrip(";"):
            continue  # multiple statements can use unrelated tables
        if sql not in memo:
            memo[sql] = columns_used(sql, engine)
        per: dict[str, dict[str, bool]] = {t: dict(c) for t, c in (memo[sql] or {}).items()}
        hint = hints_of(sql)
        eq = {m.group("c").lower() for m in EQ.finditer(sql)}
        rng = {m.group("c").lower() for m in RANGE.finditer(sql)}
        inserted = set()
        for m in INSERT_COLS.finditer(sql):
            if engine == "sqlite" and sql[:m.start()].strip():
                continue
            cols = [c.strip().strip('`"') for c in m.group(2).split(",") if re.fullmatch(r"\s*[`\"]?\w+[`\"]?\s*", c)]
            inserted.update((_bare(m.group(1)), c.lower()) for c in cols)
            per.setdefault(_bare(m.group(1)), {}).update({c: False for c in cols})
        for t in s.get("tables") or []:
            b = _bare(t)
            if not b or b.startswith("?") or "«" in t:
                continue
            per.setdefault(b, {})
            entry = tables.setdefault(b, {"columns": {}, "json": set(), "statements": 0, "final": False, "eq": Counter(),
                                          "rng": Counter(), "files": set(), "name": re.sub(r"[`\"]", "", t), "unique": set()})
            if sql in entry.setdefault("_seen", set()):
                continue
            entry["_seen"].add(sql)
            entry["statements"] += 1
            entry["files"].add(s.get("file") or "")
            if FINAL.search(sql):        # read with FINAL (by this table or another of the statement: either builds)
                entry["final"] = True
        for m in CONFLICT.finditer(sql):
            cols = tuple(c.strip().strip('`"') for c in m.group(2).split(","))
            if cols and all(re.fullmatch(r"\w+", c) for c in cols) and _bare(m.group(1)) in tables:
                tables[_bare(m.group(1))]["unique"].add(cols)
        for b, cols in per.items():
            entry = tables.get(b)
            if entry is None:
                continue
            for c, is_json in cols.items():
                if not re.fullmatch(r"\w+", c or ""):
                    continue
                if engine == "sqlite":
                    c = c.lower()
                    if c in ("rowid", "oid", "_rowid_"):
                        continue
                    entry.setdefault("uses", {}).setdefault(c, set()).add(sql)
                    if (b, c) in inserted:
                        entry.setdefault("inserted", set()).add(c)
                if is_json:
                    entry["json"].add(c)
                hints = entry["columns"].setdefault(c, Counter())
                for h in hint.get(c.lower(), ()):
                    hints[h] += 1
                if c.lower() in eq:
                    entry["eq"][c] += 1
                if c.lower() in rng:
                    entry["rng"][c] += 1
    for e in tables.values():
        e.pop("_seen", None)
    _CACHE.clear()
    _CACHE[key] = tables
    return tables


def definition(inventory: dict, name: str, engine: str, config: dict | None = None) -> dict | None:
    """A CREATE TABLE for `name` assembled from the statements of `engine` that use it, or None when no statement names a
    column of it (or the engine is not one this applies to)."""
    if engine not in ("clickhouse", "postgres", "sqlite") or not applies(engine, config):
        return None
    s = settings_of(config)
    t = _index(inventory, engine).get(_bare(name))
    if not t or not t["columns"]:
        return None
    cols = {c: "JSON" if c in t["json"] else _type_of(c, h) for c, h in sorted(t["columns"].items(), key=lambda kv: kv[0].lower())}
    if engine == "sqlite":
        return _sqlite(name, t, cols)
    n = max(t["statements"], 1)
    lower = {c.lower(): c for c in cols}
    key = [c for c, k in t["eq"].most_common() if k / n >= s["min_key_share"] and c.lower() in lower
           and not cols[c].startswith(("Array", "Map", "Tuple", "JSON"))][: s["max_key_columns"]]
    times = [c for c, _ in t["rng"].most_common() if cols.get(c) == TIME and c not in key]
    if times and len(key) < s["max_key_columns"]:
        key.append(times[0])
    typed = sum(1 for c, h in t["columns"].items() if h)
    if engine == "postgres":
        return _postgres(name, t, cols, key, typed)
    eng = "ReplacingMergeTree" if t["final"] else "MergeTree"
    if t["final"]:
        # a ReplacingMergeTree keeps one row per sort key: a key of filter columns alone (or none) would fold the generated
        # rows into a handful, so the row's own identity (an `id`-like column its statements name) ends the key
        scalar = [c for c in cols if not cols[c].startswith(("Array", "Map", "Tuple", "JSON"))]
        ident = next((c for pat in IDENTITY for c in scalar if re.search(pat, c, re.I) and c not in key), None)
        if ident:
            key.append(ident)
        elif not key:
            key = scalar[: s["max_key_columns"]]
    exact = ".".join(f"`{p}`" for p in re.sub(r"[`\"]", "", name).split(".")[-2:])
    body = ",\n  ".join(f"`{c}` {typ}" for c, typ in cols.items())
    order = f"({', '.join(f'`{c}`' for c in key)})" if key else "tuple()"
    sql = f"CREATE TABLE {exact} (\n  {body}\n) ENGINE = {eng}() ORDER BY {order}"
    return {"name": re.sub(r"[`\"]", "", name), "create_sql": sql, "inferred": True, "from_usage": True, "schema_only": True,
            "source": "repository", "inferred_from": t["statements"],
            "basis": (f"Assembled by CodeCop from the {t['statements']} statement(s) that use it: the repository has no definition "
                      f"of it. {len(cols)} columns; {typed} typed from what they are compared with or passed to, the rest from "
                      f"their names or String. Sort key {order} is a guess from the columns its statements filter by"
                      + ("; ReplacingMergeTree because its statements read it with FINAL." if t["final"] else "."))}


PG_TYPE = {TIME: "timestamptz", NUM: "bigint", FLOAT: "double precision", TEXT: "text", BOOL: "boolean", UUID: "uuid",
           ARRAY: "text[]", MAP: "jsonb", "JSON": "jsonb"}


def pg_type(typ: str) -> str:
    """A PostgreSQL type for a type inferred here (the ClickHouse spelling): a declared PostgreSQL cast passes as it is."""
    if typ in PG_TYPE:
        return PG_TYPE[typ]
    if re.fullmatch(r"U?Int(?:8|16|32)", typ):
        return "integer"
    if re.fullmatch(r"U?Int\d+", typ):
        return "bigint"
    if typ.startswith(("Array", "Map", "Tuple")):
        return "jsonb"
    return typ if re.fullmatch(r"[a-z][a-z0-9_ ]*(?:\[\])?", typ) else "text"


def _pg_ident(name: str) -> str:
    return ".".join('"' + p.replace('"', '""') + '"' for p in name.split("."))


def _sqlite_type(typ: str) -> str:
    return {NUM: "INTEGER", BOOL: "INTEGER", FLOAT: "REAL"}.get(typ, "TEXT")


def _sqlite(name: str, t: dict, cols: dict[str, str]) -> dict | None:
    """A synthetic schema with only observed columns. Never invent indexes or attached databases."""
    bare = _bare(name)
    if not re.fullmatch(r"(?:main\.)?[a-z_]\w*", name, re.I) or bare.startswith("sqlite_"):
        return None
    body = [f'{_pg_ident(c)} {_sqlite_type(typ)}' for c, typ in cols.items()]
    return {"name": bare, "create_sql": f'CREATE TABLE {_pg_ident(bare)} (' + ", ".join(body) + ")",
            "inferred": True, "from_usage": True, "schema_only": True, "source": "repository",
            "inferred_from": t["statements"],
            "basis": f"Assembled from {t['statements']} statement(s). Column types estimated, no indexes assumed."}


def _postgres(name: str, t: dict, cols: dict[str, str], key: list[str], typed: int) -> dict:
    exact = ".".join(re.sub(r"[`\"]", "", name).split(".")[-2:])
    body = ",\n  ".join(f"{_pg_ident(c)} {pg_type(typ)}" for c, typ in cols.items())
    stmts = ([f"CREATE SCHEMA IF NOT EXISTS {_pg_ident(exact.split('.')[0])}"] if "." in exact else []) + \
        [f"CREATE TABLE {_pg_ident(exact)} (\n  {body}\n)"]
    lower = {c.lower() for c in cols}
    unique = sorted(u for u in t.get("unique") or () if all(c.lower() in lower for c in u))
    for u in unique:
        stmts.append(f"CREATE UNIQUE INDEX ON {_pg_ident(exact)} ({', '.join(_pg_ident(c) for c in u)})")
    if key and not any([c.lower() for c in u[:len(key)]] == [c.lower() for c in key] for u in unique):
        stmts.append(f"CREATE INDEX ON {_pg_ident(exact)} ({', '.join(_pg_ident(c) for c in key)})")
    return {"name": exact, "create_sql": ";\n".join(stmts), "inferred": True, "from_usage": True, "schema_only": True,
            "source": "repository", "inferred_from": t["statements"],
            "basis": (f"Assembled by CodeCop from the {t['statements']} statement(s) that use it: the repository has no definition "
                      f"of it. {len(cols)} columns; {typed} typed from what they are compared with or passed to, the rest from "
                      "their names or text. " + (f"One index on ({', '.join(key)}) is a guess from the columns its statements "
                                                 "filter by." if key else "No index: its statements filter by no common column.")
                      + "".join(f" Unique on ({', '.join(u)}): an INSERT's ON CONFLICT names that key." for u in unique))}


def complete(d: dict, inventory: dict, engine: str, config: dict | None = None) -> dict:
    """A repository definition (not a pulled catalog's) with the columns its statements read and it lacks: a table the
    repository defines only in part (a test fixture or a doc that names the columns it needs) is read by statements that
    name more. The added columns are typed as `definition` types them, and the basis says how many were added."""
    if engine not in ("clickhouse", "postgres", "sqlite") or not applies(engine, config) or d.get("source") == "real catalog" \
            or d.get("from_usage") or d.get("migration_schema"):
        return d
    # Module-level declarations supply the full column order. Appending obsolete fields
    # named by old migrations breaks positional INSERTs against the current schema.
    if any(table.get("schema_source") == "declaration" and table.get("name") == d.get("name")
           for table in (inventory or {}).get("tables") or []):
        return d
    t = _index(inventory, engine).get(_bare(d.get("name") or ""))
    if not t or not t["columns"]:
        return d
    from .definitions import _add_columns, _def_columns
    got = _def_columns(d, engine)
    if got is None:
        return d
    have = {c.strip("`\"").lower() for c in got[1]}
    if engine == "sqlite":
        # A lone reference could be a typo or a quoted string. Require independent evidence before
        # extending an existing definition. ALTERs already present in the script take precedence.
        from .loopschema import ALTER_ADD
        from .rank import CREATE_COLUMNS
        script = d.get("create_sql") or ""
        for stmt in script.split(";"):
            if m := ALTER_ADD.match(stmt):
                added = stmt[m.end():].split()
                if added:
                    have.add(_bare(added[0]))
        adds = [f'{_pg_ident(c)} {_sqlite_type(_type_of(c, h))}' for c, h in sorted(t["columns"].items())
                if c not in have and (c in t.get("inserted", ()) or len(t["uses"][c]) >= 2)]
    elif engine == "postgres":
        adds = [f"{_pg_ident(c)} {pg_type(_type_of(c, h))}" for c, h in sorted(t["columns"].items())
                if c.lower() not in have and c not in t["json"]]
    else:
        adds = [f"`{c}` {'JSON' if c in t['json'] else _type_of(c, h)}" for c, h in sorted(t["columns"].items())
                if c.lower() not in have]
    if not adds:
        return d
    if engine == "sqlite":
        # SQLite column declarations must precede table constraints.
        create = CREATE_COLUMNS.search(script)
        if not create or _bare(create.group(1)) != _bare(d["name"]):
            return d
        script = script[:create.end()] + ", ".join(adds) + ", " + script[create.end():]
    else:
        script = _add_columns(d.get("create_sql") or "", d["name"], adds)
    if script == d.get("create_sql"):
        return d
    return {**d, "create_sql": script, "inferred": True, "usage_columns": len(adds), "inferred_from": t["statements"],
            "basis": (d.get("basis") or "").rstrip() + f" {len(adds)} column(s) its statements read and the definition lacks were "
                     "added, typed from how they are used."}
