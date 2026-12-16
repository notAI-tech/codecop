"""Loop members benchmarked on the repository's own schema, with no agent: `codecop bench` without rank.json.

The loop benchmark (loopbench.py) needs the member's statement as it runs and the tables it reads built in the
sandbox. When the statement is fixed text in the code (literal or constant) with placeholders on columns of known type,
loopbench.synthesize makes it runnable by rule. What is missing without the paid steps is the rest of the bench input:

  table definitions   from the repository: the CREATE TABLE the code or a migration runs (SQLite schemas are often
                      created in code strings; discover records each statement as a `ddl` call site), else one written
                      from the inventory's columns; the CREATE INDEX statements of the code and the inventory's indexes
  a data profile      from the columns alone ("schema only, no agent"), as joins.schema_profile does: the generator kind
                      follows the type and the name, literals the code compares a column with become its values, and
                      `rows` is a setting (`schema_rows`, default 100,000), said as a guess
  candidates          each qualifying member and its driver, synthesized from their own SQL; the values of their
                      parameters are put on a few rows of the table they filter (a fixture), so the statement selects
                      rows. They carry no variants of their own: what is judged is the loop (loops.json).

Everything made here is labelled (`source: repository`, `basis: schema only`), and nothing is a finding unless the
sandbox measured it: the loop's verdict rule is loopbench's.
"""

from __future__ import annotations

import copy
import re
from math import prod

from . import loopbench
from .engines.pg_ddl import split_statements, statement_kind

DEFAULTS = {"schema_rows": 100_000, "fixture_share": 0.002, "fixture_min_rows": 20, "key_rows_per_value": 10,
            "max_literal_values": 12, "max_members": 400}

CREATE_TABLE = re.compile(r"^\s*CREATE\s+(?:(?:TEMP|TEMPORARY)\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?((?:[`\"\[]?\w+[`\"\]]?\.)?[`\"\[]?[\w$]+[`\"\]]?)", re.I)
CREATE_INDEX = re.compile(r"^\s*CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?([`\"\[]?[\w.$]+[`\"\]]?)\s+ON\s+([`\"\[]?[\w.$]+[`\"\]]?)", re.I)
ALTER_ADD = re.compile(r"^\s*ALTER\s+TABLE\s+([`\"\[]?[\w.$]+[`\"\]]?)\s+ADD\s+(?:COLUMN\s+)?", re.I)


def settings_of(config: dict | None) -> dict:
    out = dict(DEFAULTS)
    for k, v in (config or {}).items():
        if k in DEFAULTS and isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
            out[k] = type(DEFAULTS[k])(v)
    return out


def _bare(name: str) -> str:
    return re.sub(r"[`\"\[\]]", "", name or "").split(".")[-1].lower()


def _statements(site: dict) -> list[str]:
    return [s for s in split_statements(site.get("sql") or "") if s.strip()]


def _fits_engine(site: dict, engine: str) -> bool:
    return (site.get("engine") or "") in (engine, "")


# ---------------------------------------------------------------------------- definitions

def _nearness(path: str, near: list[str]) -> int:
    """How many path parts a definition's file shares with the files of the statements that read the table, summed."""
    parts = (path or "").split("/")[:-1]
    total = 0
    for f in near:
        other = f.split("/")[:-1]
        n = 0
        while n < min(len(parts), len(other)) and parts[n] == other[n]:
            n += 1
        total += n
    return total


def predicate_unknown(ix: dict) -> bool:
    """A partial index whose condition could not be written as SQL: built as a whole-table index it would serve reads
    the real one does not, so it is left out (it serves no read)."""
    return bool(ix.get("partial")) and not ix.get("where")


def sqlite_definition(inventory: dict, name: str, near: list[str] | None = None) -> dict | None:
    """The CREATE TABLE (and its indexes) the repository runs for an SQLite table, comments dropped. A statement the code
    defines outside tests wins over a fixture, then explicit SQLite over unlabelled, then proximity to readers
    (`near`: their files; two stores of one repository can each have a table of that name), the longest
    over shorter copies; a statement SQLite itself does not accept is passed over. Without one, a definition written
    from the inventory's columns (`inferred`)."""
    import sqlite3
    from . import sqlite_migrations
    from .discover.schema import is_down_migration, superseded
    want = _bare(name)
    table = next((t for t in (inventory or {}).get("tables") or [] if _bare(t["name"]) == want and not t.get("engine")), None)
    found: list[tuple[tuple, str, dict]] = []
    indexes: dict[str, str] = {}
    alters: list[str] = []
    migrations: dict[str, list] = {}
    for s in (inventory or {}).get("call_sites") or []:
        if s.get("statement") not in ("ddl", "other", "unknown") or not _fits_engine(s, "sqlite"):
            continue
        if table and superseded(table.get("schema_source"), (table.get("defined_at") or [""])[0], s.get("file") or ""):
            continue
        if is_down_migration(s.get("file") or ""):
            continue
        test = s.get("is_test") or s.get("role") == "test"
        group = None if test else sqlite_migrations.group(s)
        for stmt in _statements(s):
            if group is not None:
                migrations.setdefault(group, []).append((f"{s['file']}:{s.get('line', 0)}", stmt))
            m = CREATE_TABLE.match(stmt)
            if m and _bare(m.group(1)) == want:
                try:
                    sqlite3.connect(":memory:").execute(stmt)
                except Exception:          # noqa: BLE001 - a statement SQLite rejects is not this table's SQLite definition
                    continue
                found.append(((not test, s.get("engine") == "sqlite", _nearness(s.get("file") or "", near or []), len(stmt)), stmt, s))
                continue
            if test:
                continue  # test-only indexes and alterations must not modify the application's schema
            m = CREATE_INDEX.match(stmt)
            if m and _bare(m.group(2)) == want and s.get("engine") == "sqlite":
                indexes.setdefault(_bare(m.group(1)), stmt)
                continue
            m = ALTER_ADD.match(stmt)
            if m and _bare(m.group(1)) == want and s.get("engine") == "sqlite":
                alters.append(stmt)
    for ix in (table or {}).get("indexes") or []:
        if ix.get("name") and ix.get("columns") and not ix.get("primary") and _bare(ix["name"]) not in indexes \
                and not predicate_unknown(ix):
            cols = [_pg_ident(c) for c in ix["columns"]] if table.get("schema_source") == "declaration" else ix["columns"]
            indexes[_bare(ix["name"])] = (f"CREATE {'UNIQUE ' if ix.get('unique') else ''}INDEX \"{ix['name']}\" ON \"{want}\" "
                                          f"({', '.join(cols)})" + (f" WHERE {ix['where']}" if ix.get("where") else ""))
    fixture = False
    if table and not table.get("test_only") and table.get("schema_source") != "test_fixtures" and table.get("columns"):
        found = [entry for entry in found if entry[0][0]]
    sqlite_migrations.reconcile(migrations)
    if migrations and not any(entry[0][0] for entry in found):
        # A rename may introduce the requested name without any CREATE under that name.
        for folder in sorted(migrations, key=lambda d: -_nearness(d + "/", near or [])):
            _, current = sqlite_migrations.current(migrations[folder], want)
            if current:
                return current
    if found:
        found.sort(key=lambda f: f[0], reverse=True)
        score, stmt, site = found[0]
        group = sqlite_migrations.group(site)
        if group is not None and group in migrations:
            known, current = sqlite_migrations.current(migrations[group], want)
            if known:
                return current
        fixture = not score[0]
        where = f"{site.get('file')}:{site.get('line')}"
        inferred = fixture
    elif table and table.get("columns"):
        fixture = table.get("test_only") or table.get("schema_source") == "test_fixtures"
        # a type SQLite cannot parse (a language's own spelling, `time.Time`, `[]string`) is built as text, never a failed table
        cols = [f'"{c["name"]}" {c.get("type") if re.fullmatch(r"[A-Za-z][\w ]*(?:\(\s*\d+\s*(?:,\s*\d+\s*)?\))?", c.get("type") or "") else "TEXT" if c.get("type") else ""}'.rstrip()
                for c in table["columns"]]
        pk = table.get("primary_key") or ""
        one = next((i for i, c in enumerate(table["columns"]) if pk and c["name"].lower() == pk.strip().strip('"`').lower()
                    and re.search(r"int", c.get("type") or "", re.I)), None)
        if one is not None:
            # one integer key: the rowid, as an ORM builds it on SQLite (only the exact `INTEGER PRIMARY KEY` is)
            cols[one], pk = f'"{table["columns"][one]["name"]}" INTEGER PRIMARY KEY', ""
        elif pk and table.get("schema_source") == "declaration":
            pk = _pg_ident(pk)
        stmt = f'CREATE TABLE "{want}" (\n  ' + ",\n  ".join(cols) + (f",\n  PRIMARY KEY ({pk})" if pk else "") + "\n)"
        where = (table.get("defined_at") or [""])[0]
        inferred = True
    else:
        return None
    # an ALTER TABLE that adds a column the CREATE TABLE lacks: run after it, so a statement naming the column builds
    script = ";\n".join([stmt] + alters + list(indexes.values()))
    return {"name": want, "create_sql": script, "inferred": inferred, "source": "repository",
            "basis": f"Written by CodeCop from the repository's definition at {where}" +
                     (" (test fixture)" if fixture else " (columns only)" if inferred else "") + "."}


PG_TYPE_OF = [
    # Prisma, SQLAlchemy / SQLModel, Django, Python annotations and SQL spellings -> a PostgreSQL type the sandbox builds
    (r"^(?:uuid|uuidfield|uuid4|uuidstr|guid)$", "uuid"),
    (r"^(?:bigint|biginteger|bigautofield|bigserial|int8|int64|bigintegerfield|positivebigintegerfield)$", "bigint"),
    (r"^(?:smallint|smallinteger|int2|smallintegerfield|positivesmallintegerfield|tinyint)$", "smallint"),
    (r"^(?:int|integer|int4|serial|autofield|integerfield|positiveintegerfield|foreignkey|onetoonefield|int32|mediumint)$", "integer"),
    (r"^(?:bool|boolean|booleanfield|nullbooleanfield)$", "boolean"),
    (r"^(?:datetime|datetimefield|timestamp|timestamptz|utctimestamp|timestamp with time zone|timestamp without time zone|"
     r"awaredatetime|datetime64|datetime\w*)$", "timestamptz"),
    (r"^(?:date|datefield)$", "date"),
    (r"^(?:time|timefield)$", "time"),
    (r"^(?:interval|timedelta|durationfield)$", "interval"),
    (r"^(?:float|double|double precision|real|float8|float4|floatfield|float64|float32|numberfield)$", "double precision"),
    (r"^(?:decimal|numeric|decimalfield|money)$", "numeric"),
    (r"^(?:json|jsonb|jsonfield|jsonvariant|json_|jsondict|jsonlist|jsontype|dict|list|hstore|mutabledict|mutablelist)$", "jsonb"),
    (r"^(?:bytes|bytea|blob|largebinary|binaryfield|binary|varbinary|longblob)$", "bytea"),
    (r"^(?:inet|cidr|genericipaddressfield|ipaddressfield)$", "text"),
]


def pg_type_of(raw: str) -> str:
    """A PostgreSQL type for a column type as the repository's schema spells it (Prisma `String[]`, SQLAlchemy
    `BigInteger`, Django `ForeignKey`, a Python annotation `UUID`): an unknown or empty one is `text`."""
    t = re.sub(r"\s+(?:NOT\s+NULL|NULL|PRIMARY\s+KEY|UNIQUE|DEFAULT\b.*|REFERENCES\b.*|@.*|\?)$", "", (raw or "").strip(), flags=re.I).strip()
    array = t.endswith("[]")
    t = t[:-2] if array else t
    t = re.sub(r"^(?:Nullable|LowCardinality|Optional|Mapped)\((.*)\)$", r"\1", t)
    base = re.sub(r"\(.*\)$", "", t).strip().split(".")[-1].lower()
    out = "text"
    for pat, pg in PG_TYPE_OF:
        if re.match(pat, base):
            out = pg
            break
    else:
        if re.fullmatch(r"(?:varchar|character varying|char|character|nvarchar)(?:\s*\(\d+\))?", t, re.I):
            out = "text"
    return out + ("[]" if array else "")


def _pg_ident(name: str) -> str:
    return ".".join('"' + p.replace('"', '""') + '"' for p in name.split("."))


SERIAL = re.compile(r"^(?:small|big)?serial[248]?\b", re.I)


def _filled_default(pg: str, key: bool) -> str:
    """A default for a column the schema says is filled when an insert leaves it out (`.defaultRandom()`, `serial`,
    `$defaultFn(cuid)`): an INSERT the code writes without it then runs. A key's identity starts past generated rows."""
    if pg == "uuid":
        return " DEFAULT gen_random_uuid()"
    if pg in ("integer", "bigint", "smallint"):
        return " GENERATED BY DEFAULT AS IDENTITY (START WITH 1000000001)" if key else ""
    if pg == "text" and key:
        return " DEFAULT gen_random_uuid()::text"
    if pg.startswith("timestamp"):
        return " DEFAULT now()"
    return " DEFAULT current_date" if pg == "date" else ""


def _postgres_sibling(inventory: dict, table: dict) -> dict:
    """A project may ship parallel mysql/, postgres/ and sqlite/ migrations.
    The merged inventory keeps one column list. If another dialect won, rebuild
    from the matching PostgreSQL migration tree, including its own indexes."""
    from .discover import schema

    paths = [d.rsplit(":", 1)[0] for d in table.get("defined_at") or []]
    if len(paths) < 2:
        return table
    # Require sibling dialect directories. A similarly named table from an
    # unrelated service is not a replacement for this one.
    source = re.match(r"^((?:.*/)?)(?:mysql|sqlite3?)/", paths[0], re.I)
    if not source:
        return table
    sibling = re.compile(re.escape(source[1]) + r"(?i:postgres(?:ql)?|pg)/")
    pg_dirs = {m[0] for path in paths if (m := sibling.match(path))}
    if len(pg_dirs) != 1:
        return table
    folder = pg_dirs.pop()
    found, indexes, added, dropped = [], [], [], []
    for site in inventory.get("call_sites") or []:
        rel = site.get("file") or ""
        if site.get("statement") != "ddl" or site.get("is_test") or not rel.startswith(folder) or schema.is_down_migration(rel):
            continue
        sql = site.get("sql") or ""
        if rel in paths and re.search(r"\bCREATE\b", sql, re.I):
            for candidate in schema.find_tables(rel, sql):
                if candidate.name != table["name"] or candidate.engine:
                    continue
                start = int(site.get("line") or 1) - 1
                candidate.defined_at = [f"{rel}:{int(loc.rsplit(':', 1)[1]) + start}" for loc in candidate.defined_at]
                found.append(candidate)
        if "INDEX" in sql.upper():
            indexes.extend(schema.find_indexes(rel, sql))
            dropped.extend(schema.find_dropped_indexes(rel, sql))
        if "ALTER" in sql.upper():
            added.extend(schema.find_added_columns(rel, sql))
    merged = schema.merge_tables(found, indexes=indexes, added=added, dropped=dropped)
    return merged[0].to_dict() if len(merged) == 1 and merged[0].columns else table


def postgres_definition(inventory: dict, name: str, cfg: dict | None = None) -> dict | None:
    """A CREATE TABLE PostgreSQL builds for a table the repository defines (its models, Prisma schema or migrations,
    as discover recorded them in `tables`), written by CodeCop for a loop's statements when no ranked candidate reads the
    table: every name quoted as the code spells it, each type made a PostgreSQL one (pg_type_of), a one-column primary
    key kept (its column generated unique), the schema's indexes kept, unique ones unique (the load drops generated rows
    that repeat their columns). None when the repository has no columns for it."""
    from .definitions import _schema_tables
    want = _bare(name)
    plain = re.sub(r'[`"\[\]]', "", name or "").lower()
    # a schema-qualified name (`archive.orders`) is that table when the repository defines it, else the bare name's
    t = next((x for x in (inventory or {}).get("tables") or [] if "." in plain and (x.get("name") or "").lower() == plain),
             None) or _schema_tables(inventory).get(want)
    if t is None or not t.get("columns") or t.get("engine"):
        return None
    t = _postgres_sibling(inventory, t)
    # as the statement names it: `auth.users` is built in its schema, `"LiteLLM_TeamTable"` keeps its case
    exact = ".".join(re.sub(r'[`"\[\]]', "", name).split(".")[-2:])
    pk = [c.strip().strip('"`') for c in re.split(r"\s*,\s*", t.get("primary_key") or "") if c.strip()]
    cols, typed = [], 0
    for c in t["columns"]:
        if not c.get("name"):
            continue
        pg = pg_type_of(c.get("type") or "")
        typed += bool((c.get("type") or "").strip())
        key = len(pk) == 1 and c["name"].lower() == pk[0].lower()
        ref = c.get("references") or {}
        # a serial column (`bigserial`, Ecto's implicit key) is filled by the database as a default is
        filled = c.get("default") or SERIAL.match((c.get("type") or "").strip())
        cols.append(f"{_pg_ident(c['name'])} {pg}" + (_filled_default(pg, key) if filled else "") + (" PRIMARY KEY" if key else "")
                    + (f" REFERENCES {_pg_ident(ref['table'])} ({_pg_ident(ref['column'])})" if ref.get("table") and ref.get("column") else ""))
    if not cols:
        return None
    names = {c["name"].lower() for c in t["columns"] if c.get("name")}
    if len(pk) > 1 and all(x.lower() in names for x in pk):
        # a composite primary key is the table's key, not a plain index: what keys a row (keyset paging, ON CONFLICT)
        cols.append(f"PRIMARY KEY ({', '.join(_pg_ident(next(c['name'] for c in t['columns'] if (c.get('name') or '').lower() == x.lower())) for x in pk)})")
    stmts = ([f"CREATE SCHEMA IF NOT EXISTS {_pg_ident(exact.split('.')[0])}"] if "." in exact else []) + \
        [f"CREATE TABLE {_pg_ident(exact)} (\n  " + ",\n  ".join(cols) + "\n)"]
    seen = set()
    for ix in t.get("indexes") or []:
        ic = [x for x in ix.get("columns") or [] if x]
        if not ic or ix.get("primary") or any(x.lower() not in names for x in ic) or (tuple(ic), ix.get("where")) in seen \
                or predicate_unknown(ix):
            continue
        seen.add((tuple(ic), ix.get("where")))
        # a unique index stays unique: `INSERT ... ON CONFLICT (its columns)` needs it, and the load keeps the rows it allows
        # (datagen_postgres builds unique indexes before the load and drops duplicates with ON CONFLICT DO NOTHING)
        stmts.append(f"CREATE {'UNIQUE ' if ix.get('unique') else ''}INDEX ON {_pg_ident(exact)} ({', '.join(_pg_ident(x) for x in ic)})"
                     + (f" WHERE {ix['where']}" if ix.get("where") else ""))
    where = (t.get("defined_at") or [""])[0]
    unique = sorted({ix["columns"][0] for ix in t.get("indexes") or [] if ix.get("unique") and not ix.get("partial") and len(ix.get("columns") or []) == 1
                     and ix["columns"][0].lower() in names} | ({pk[0]} if len(pk) == 1 else set()))
    return {"name": exact, "create_sql": ";\n".join(stmts), "inferred": True, "source": "repository", "schema_only": True,
            "unique_columns": unique,
            "basis": f"Written by CodeCop from the repository's definition at {where} (columns, keys and indexes; "
                     f"{typed} of {len(names)} column types given there, the rest text). Schema only: no agent, no sample."}


def definition(inventory: dict, name: str, engine: str, near: list[str] | None = None) -> dict | None:
    if engine == "sqlite":
        return sqlite_definition(inventory, name, near)
    if engine == "postgres":
        return postgres_definition(inventory, name)
    from .joins import repository_definition
    return repository_definition(inventory, name, engine)


# ---------------------------------------------------------------------------- a profile from the columns

KIND_NAME = re.compile(r"(?:^|_)(?:kind|type|status|state|language|lang|category|level|severity|mode|role|phase|scope_kind)$", re.I)
TIME_NAME = re.compile(r"(?:_at|_on|_time|_ts|^ts|timestamp|^created|^updated|^date)$", re.I)
KEY_NAME = re.compile(r"(?:^id$|_id$|Id$|_key$|^key$|_hash$|^hash$|_uuid$|^uuid$)", re.I)
NAMEISH = re.compile(r"(?:name|path|file|url|qualified|signature|label|title|email|package|module|symbol)$", re.I)
LITERAL = re.compile(r"""[`"\[]?(\w+)[`"\]]?\s*(?:=|==|!=|<>)\s*'([^'\n]{1,60})'|[`"\[]?(\w+)[`"\]]?\s+IN\s*\(((?:\s*'[^'\n]{1,60}'\s*,?)+)\)""", re.I)


def literals_by_column(inventory: dict, table: str, engine: str) -> dict[str, list[str]]:
    """Values the code compares a column of this table with (`status = 'open'`, `kind IN ('a', 'b')`)."""
    out: dict[str, list[str]] = {}
    want = _bare(table)
    for s in (inventory or {}).get("call_sites") or []:
        if s.get("is_test") or s.get("role") == "test":
            continue
        if (s.get("engine") or "") != engine or want not in {_bare(t) for t in s.get("tables") or []}:
            continue
        for m in LITERAL.finditer(s.get("sql") or ""):
            col = (m.group(1) or m.group(3) or "").lower()
            values = [m.group(2)] if m.group(2) is not None else re.findall(r"'([^'\n]{1,60})'", m.group(4) or "")
            for v in values:
                if v not in out.setdefault(col, []):
                    out[col].append(v)
    return out


def column_spec_sqlite(col: str, declared: str, rows: int, *, rowid: bool, literals: list[str] | None, cfg: dict) -> dict:
    from .datagen_sqlite import affinity, is_boolean, is_time
    aff = affinity(declared)
    spec: dict = {"name": col, "source": "schema only, no agent", "confidence": "low", "evidence": "inferred"}
    if rowid:
        spec.update(kind="unique")
    elif literals and not (KEY_NAME.search(col) and not KIND_NAME.search(col)):
        values = [{"value": v, "weight": 1} for v in literals[: cfg["max_literal_values"]]]
        spec.update(kind="categorical", values=values + [{"value": f"{col}-other", "weight": 1}] if aff == "TEXT" or aff == "NUMERIC" else values,
                    source="schema only: the values the code compares it with")
    elif is_boolean(declared):
        spec.update(kind="int", min=0, max=1)
    elif is_time(declared) or (TIME_NAME.search(col) and aff in ("INTEGER", "TEXT", "NUMERIC")):
        spec.update(kind="timestamp", days_back=30, distribution="uniform")
    elif KIND_NAME.search(col):
        spec.update(kind="key", distinct=20, distribution="skewed", source="schema only: a type-like name, 20 values, skewed (a guess)")
    elif KEY_NAME.search(col) or (NAMEISH.search(col) and aff == "TEXT"):
        per = max(int(cfg["key_rows_per_value"]), 1) if not NAMEISH.search(col) else 2
        spec.update(kind="key", distinct=max(rows // per, 20), distribution="uniform",
                    source=f"schema only: a key-like name, about {per} rows per value (a guess)")
    elif aff == "INTEGER":
        spec.update(kind="int", min=0, max=1000)
    elif aff in ("REAL", "NUMERIC"):
        spec.update(kind="float", min=0, max=1000)
    elif aff == "BLOB" and declared.strip():
        spec.update(kind="text", avg_len=32)
    else:
        spec.update(kind="text", avg_len=32)
    return spec


def _expand_composite_keys(specs: list[dict], inventory: dict, name: str, rows: int) -> None:
    """Two literal filters do not mean that their product can populate a composite unique index.
    Let a name-like key take other values too, retaining the observed names for matching queries."""
    if rows <= 1 or sum(s.get("kind") == "categorical" for s in specs) < 2:
        return
    table = next((t for t in (inventory or {}).get("tables") or [] if t["name"] == name and not t.get("engine")), {})
    by_name = {s["name"]: s for s in specs}
    for ix in table.get("indexes") or []:
        names = ix.get("columns") or []
        if len(names) < 2 or not ix.get("unique") or ix.get("partial") or ix.get("where"):
            continue
        keys = [by_name.get(c, {}) for c in names]
        if not all(s.get("kind") == "categorical" for s in keys):
            continue
        if prod(len(s["values"]) for s in keys) >= rows:
            continue
        for key in reversed(keys):
            if not NAMEISH.search(key["name"]) or key["values"][-1]["value"] != key["name"] + "-other":
                continue
            pinned = [{"value": v["value"], "share": 1 / rows} for v in key.pop("values")[:-1]]
            key.update(kind="key", distinct=rows, distribution="uniform", pinned=pinned,
                       source="schema only: varied to populate a composite unique key, including values from code")
            break


def schema_profile(d: dict, inventory: dict, engine: str, cfg: dict) -> dict:
    """A data profile for one table from its definition alone: no agent, no sample."""
    from .rank import _columns
    rows = int(cfg["schema_rows"])
    got = _columns(d.get("create_sql") or "", d.get("name") or "")
    literals = literals_by_column(inventory, d["name"], engine)
    if engine == "sqlite":
        from . import sqlite_json
        documents = sqlite_json.columns(inventory, _bare(d["name"]))
        if not got:
            from .definitions import fts5_columns
            got = (0, {name: f"{name} TEXT" for name in fts5_columns(d)})
    specs = []
    for col, text in (got[1] if got else {}).items():
        words = text.split()
        declared = " ".join(w for w in words[1:3] if not re.match(r"^(?:PRIMARY|NOT|NULL|DEFAULT|UNIQUE|REFERENCES|CHECK|COLLATE|GENERATED|AS|CONSTRAINT)$", w, re.I))
        rowid = bool(re.search(r"\bPRIMARY\s+KEY\b", text, re.I)) or (col.lower() == "id" and "INT" in declared.upper()) or \
            col.lower() in {c.lower() for c in d.get("unique_columns") or []}      # a unique index of the schema: one row per value
        if re.search(r"\bGENERATED\b|\bAS\s*\(", text, re.I) and not re.search(r"\bGENERATED\s+BY\s+DEFAULT\s+AS\s+IDENTITY\b", text, re.I):
            continue        # computed by the database; a by-default identity key is generated like any key (the code's `id = 1` finds it)
        if engine == "sqlite" and not rowid and (col.lower() in documents or re.match(r"^JSONB?\b", declared, re.I)):
            values = sqlite_json.samples(literals.get(col.lower(), [])[:cfg["max_literal_values"]], documents.get(col.lower(), False))
            specs.append(dict(name=col, kind="categorical", values=values, confidence="low", evidence="inferred",
                              source="schema only: JSON declaration or JSON function input, synthetic document contents"))
            continue
        specs.append(column_spec_sqlite(col, declared, rows, rowid=rowid, literals=literals.get(col.lower()), cfg=cfg)
                     if engine == "sqlite" else _known_spec(_generic_spec(col, declared, rows, rowid), d, inventory, engine))
    if engine == "sqlite":
        _expand_composite_keys(specs, inventory, d["name"], rows)
    # the partition key's columns (but its time) get a few values together (loadfit.per_column), not one per row or
    # nearly: a table partitioned by two uuids and the day made one partition, and one part, per row
    from .loadfit import partition_columns, per_column
    keyed = [s for s in specs if s["name"] in partition_columns(d.get("create_sql") or "", {s["name"] for s in specs})
             and s.get("kind") in ("unique", "key", "int", "float", "text")]
    for s in keyed:
        s.update(kind="key", distinct=min(per_column(len(keyed)), int(s.get("distinct") or 1 << 62) if s.get("kind") == "key" else 1 << 62))
        for k in ("min", "max", "avg_len"):
            s.pop(k, None)
    return {"name": d["name"], "rows": rows, "rows_basis": f"schema only: {rows:,} rows (setting schema_rows)", "rows_confidence": "low",
            "basis": "schema only, no agent", "columns": specs, "fixtures": [], "relations": []}


def _known_spec(spec: dict, d: dict, inventory: dict, engine: str) -> dict:
    """A status-like text column (`status`, `state`, `phase`) generated as a made-up key takes the values the repository
    names for it instead, most rows in its terminal states when those can be read (knownvalues.weighted)."""
    from . import knownvalues
    if spec.get("kind") != "key" or not knownvalues.status_like(spec["name"]):
        return spec
    values = knownvalues.domain(inventory, engine, d.get("name") or "", spec["name"])
    if len(values) < 2:
        return spec
    weighted, words = knownvalues.weighted(spec["name"], values)
    return {**{k: v for k, v in spec.items() if k not in ("distinct", "distribution")}, "kind": "categorical", "values": weighted,
            "source": "schema only: " + words}


def _generic_spec(col: str, declared: str, rows: int, rowid: bool) -> dict:
    spec = {"name": col, "source": "schema only, no agent", "confidence": "low", "evidence": "inferred"}
    t = declared.lower()
    if rowid:
        spec.update(kind="unique")
    elif re.search(r"time|date", t):
        spec.update(kind="timestamp", days_back=30)
    elif re.search(r"int|serial", t):
        spec.update(kind="key", distinct=max(rows // 10, 20)) if KEY_NAME.search(col) else spec.update(kind="int", min=0, max=1000)
    elif re.search(r"bool", t):
        spec.update(kind="categorical", values=[{"value": "true"}, {"value": "false"}])
    elif t.startswith("uuid"):
        spec.update(kind="key", distinct=max(rows // 10, 20))      # generated text never parses as a uuid
    elif re.search(r"real|double|float|numeric|decimal", t):
        spec.update(kind="float", min=0, max=1000)
    elif KEY_NAME.search(col) or KIND_NAME.search(col):
        spec.update(kind="key", distinct=20 if KIND_NAME.search(col) else max(rows // 10, 20))
    else:
        spec.update(kind="text", avg_len=32)
    return spec


# ---------------------------------------------------------------------------- the bench input

def _value_for(spec: dict | None, typ: str) -> object:
    """A value the generated data holds for this column, without a fixture: the most common one where that is known."""
    from .datagen_sqlite import affinity
    if spec is None:
        return None
    kind = spec.get("kind")
    numeric = affinity(typ) in ("INTEGER", "REAL", "NUMERIC")
    if kind in ("key", "unique"):
        return 0 if numeric else f"{spec.get('prefix') or spec['name'] + '_'}0"
    if kind == "categorical":
        return (spec.get("values") or [{}])[0].get("value")
    return None


def extend(rank: dict, profile: dict | None, patterns_doc: dict, inventory: dict, settings: dict | None = None,
           loop_settings: dict | None = None, agent_statements: dict | None = None) -> tuple[dict, dict | None, dict]:
    """rank and profile with the loop members (and their drivers) that no candidate stands for, made runnable by rule
    from their own SQL or their ORM call's translation (loopbench.member_text), each table they read that the rank does
    not load written from the repository's schema (postgres_definition: `source: repository`, `schema_only`) and given a
    profile from its columns alone (`basis: schema only, no agent`). The rank's own definitions and profiles are kept as
    they are. Returns (rank, profile, report: {wanted, covered, built, tables_added, not_built: {why: n}, why_by_site}).
    PostgreSQL and SQLite; nothing changes for other engines."""
    engine = rank.get("engine") or ""
    cfg = settings_of(settings)
    lcfg = loopbench.settings_of(loop_settings)
    report = {"wanted": 0, "covered": 0, "built": 0, "tables_added": [], "not_built": {}, "why_by_site": {}, "over_max": 0}
    if engine not in ("postgres", "sqlite") or not patterns_doc:
        return rank, profile, report
    sites = {s.get("id"): s for s in (inventory or {}).get("call_sites") or []}
    covered = {str(c.get("id")) for c in rank.get("candidates") or [] if c.get("baseline_sql") and c.get("sql_from") != "query_log"}
    covered |= {str(sid) for c in rank.get("candidates") or [] for sid in (c.get("observed") or {}).get("places") or []}
    rank = copy.deepcopy(rank)
    loaded = {_bare(d["name"]): d for d in rank.get("table_definitions") or []}
    added: dict[str, dict] = {}
    wanted: list[tuple[dict, str]] = []
    seen: set = set()
    for p in patterns_doc.get("patterns") or []:
        ok, _ = loopbench.qualify(p, lcfg)
        if not ok:
            continue
        ids = [(m["site_id"], "member") for m in loopbench.qualifying_members(p)] + \
              [(sid, "driver") for sid in (p.get("driver") or {}).get("site_ids") or []]
        for sid, role in ids:
            s = sites.get(sid)
            if s is None or sid in seen or (s.get("engine") or engine) != engine:
                continue
            seen.add(sid)
            wanted.append((s, role))
    report["wanted"] = sum(1 for _, r in wanted if r == "member")
    from collections import Counter
    why: Counter = Counter()
    out = []
    max_n = int(cfg["max_members"])
    for s, role in wanted:
        if str(s["id"]) in covered:
            report["covered"] += role == "member"
            continue
        if len(out) >= max_n:
            report["over_max"] += 1
            continue
        def defs_for(names: list[str]) -> tuple[dict[str, dict], list[str]]:
            got, lacking = {}, []
            for raw in names:
                t = _bare(raw)
                d = loaded.get(t) or added.get(t) or definition(inventory, re.sub(r'[`"]', "", raw), engine)
                if d is None:
                    lacking.append(t)
                else:
                    got[t] = d
            return got, lacking
        tables = [_bare(t) for t in s.get("tables") or []]
        defs, lacking = defs_for(s.get("tables") or [])
        cand = None
        if lacking:
            reason = "a table it reads has no definition in the repository's schema"
        else:
            cand, reason = loopbench.synthesize(s, defs, engine, inventory)
        st = (agent_statements or {}).get(str(s["id"]))
        if cand is None and st:
            # no runnable form by rule: the paid step's per-item statement, run as the agent wrote it (sql_from agent)
            defs, lacking = defs_for(st.get("tables") or [])
            tables = [_bare(t) for t in st.get("tables") or []]
            cand, why_agent = loopbench.agent_candidate(str(s["id"]), st, s, defs, engine) if not lacking else \
                (None, "a table the agent's statement reads has no definition in the repository's schema")
            reason = f"{reason}; {why_agent}" if cand is None else reason
        if cand is not None:
            for t, d in defs.items():
                if t not in loaded and t not in added:
                    added[t] = d
            by_agent = cand.get("sql_from") == "agent"
            cand.update(sql_from="agent" if by_agent else "code", loop_role=role, built_for="loop_member",
                        schema_only=any(t in added for t in tables), finding=f"{'LA' if by_agent else 'LM'}-{len(out) + 1:03d}",
                        title=f"Loop {role} at {str(s.get('file', '')).split('/')[-1]}:{s.get('line', 0)}",
                        severity="medium", confidence="high", causes=[],
                        assumptions=list(cand.get("assumptions") or []) + [
                            ("the agent's per-item statement" if by_agent else "a loop statement made runnable by rule; every parameter "
                             "typed from the column it is compared with") + "; it carries no variants of its own: what is judged is the "
                            "loop (loops.json)"])
            out.append(cand)
            report["built"] += role == "member"
            report.setdefault("by_agent", 0)
            report["by_agent"] += by_agent and role == "member"
            continue
        if role == "member":
            why[reason] += 1
            report["why_by_site"][str(s["id"])] = reason
    report["not_built"] = dict(why.most_common())
    if not out:
        return rank, profile, report
    rank["candidates"] = list(rank.get("candidates") or []) + out
    rank["table_definitions"] = list(rank.get("table_definitions") or []) + [added[t] for t in sorted(added)]
    report["tables_added"] = sorted(added)
    prof = copy.deepcopy(profile) if profile else {"engine": engine, "tables": []}
    have = {_bare(t["name"]) for t in prof.get("tables") or []}
    for t in sorted(added):
        if t not in have:
            prof.setdefault("tables", []).append(schema_profile(added[t], inventory, engine, cfg))
    by_table = {_bare(t["name"]): t for t in prof.get("tables") or []}
    sql_of = {_bare(d["name"]): d.get("create_sql") or "" for d in rank["table_definitions"]}
    for cand in out:
        _values_on_rows(cand, by_table, cfg, sql_of)
    return rank, prof, report


ENUM_TYPE = re.compile(r"CREATE\s+TYPE\s+(?:IF\s+NOT\s+EXISTS\s+)?([\w.\"]+)\s+AS\s+ENUM\s*\(([^)]*)\)", re.I)


def enum_labels(create_sql: str, table: str, column: str) -> list[str]:
    """The labels of the enum type a column is declared with, when the definition creates that type (`CREATE TYPE
    job_status_enum AS ENUM ('queued', ...)` before the CREATE TABLE, as the repository's migrations write it); else []."""
    types = {m.group(1).replace('"', "").split(".")[-1].lower(): re.findall(r"'((?:[^']|'')*)'", m.group(2))
             for m in ENUM_TYPE.finditer(create_sql or "")}
    if not types:
        return []
    from .rank import _columns
    got = _columns(create_sql, table)
    line = next((v for k, v in (got[1] if got else {}).items() if k.replace('"', "").lower() == column.replace('"', "").lower()), "")
    words = line.split()
    typ = words[1].replace('"', "").split(".")[-1].lower() if len(words) > 1 else ""
    return [x.replace("''", "'") for x in types.get(typ, [])]


def typed_value(typ: str, column: str, n: int = 1):
    """A value of the parameter's type that generated data can hold: a uuid the generator writes, a number, a date."""
    t = (typ or "").lower().strip()
    if t.endswith("[]"):
        return "{}"                 # a list parameter (`<> ALL({ids:text[]})`) is run with the empty list
    if t == "uuid":
        return f"00000000-0000-4000-8000-{n:012d}"
    if re.match(r"^(?:small|big)?int|^integer|^numeric|^decimal|^real|^double|^float", t):
        return n
    if t.startswith("bool"):
        return True
    if re.match(r"^(?:timestamp|date)", t):
        return "2026-01-01 00:00:00"
    return f"{column}_{n}"          # as the generator writes a key or unique text column: its name, _, an index


def _values_on_rows(cand: dict, by_table: dict, cfg: dict, sql_of: dict | None = None) -> None:
    """The candidate's parameter values, each also put on a few rows of the table it filters (a fixture), so its own
    statement selects rows; the loop benchmark takes its items from the sandbox's rows. A column of an enum type takes
    one of its labels (`sql_of`: table -> its definition, which creates the type), never `status_1`: PostgreSQL refuses
    a value outside the type and the whole table is not built."""
    types = dict(PARAM_TYPES.findall(cand.get("baseline_sql") or ""))
    fixtures: dict[str, list[dict]] = {}
    for pname, where in (cand.get("synthesized") or {}).items():
        spec = next((c for c in (by_table.get(_bare(where["table"])) or {}).get("columns") or [] if c.get("name", "").lower() == where["column"].lower()), {})
        labels = enum_labels((sql_of or {}).get(_bare(where["table"]), ""), _bare(where["table"]), where["column"])
        if labels:
            # the profile's most common value when it is a label, else the type's first label
            said = sorted((v for v in spec.get("values") or [] if str(v.get("value")) in labels) if spec.get("kind") == "categorical" else [],
                          key=lambda v: -float(v.get("weight", 1)))
            value = str(said[0]["value"]) if said else labels[0]
        else:
            value = typed_value(types.get(pname, ""), where["column"])
        cand.setdefault("params", {})[pname] = value
        if spec.get("kind") == "unique" or value == "{}":
            continue        # one row per value: a fixture would repeat it (a LIMIT 1 then picks any of them)
        fixtures.setdefault(_bare(where["table"]), []).append({"column": where["column"], "value": value})
    for t, vals in fixtures.items():
        if t in by_table:
            by_table[t].setdefault("fixtures", []).append({"id": cand["finding"], "values": vals, "share": float(cfg["fixture_share"]),
                                                           "min_rows": int(cfg["fixture_min_rows"]),
                                                           "basis": "schema only: the statement's parameter values on a few rows"})


PARAM_TYPES = re.compile(r"\{(\w+)\s*:\s*([^{}]+?)\}")


def augment(patterns_doc: dict, inventory: dict, engine: str, settings: dict | None = None,
            loop_settings: dict | None = None) -> tuple[dict | None, dict | None, list[str]]:
    """(rank, profile, notes) for the loop members of `engine` that can run by rule on the repository's own schema, or
    (None, None, notes) when none can."""
    cfg = settings_of(settings)
    lcfg = loopbench.settings_of(loop_settings)
    notes: list[str] = []
    sites = {s.get("id"): s for s in (inventory or {}).get("call_sites") or []}
    definitions: dict[str, dict] = {}
    missing: set[str] = set()

    def table_def(t: str) -> dict | None:
        key = _bare(t)
        if key not in definitions and key not in missing:
            d = definition(inventory, key, engine, readers.get(key))
            if d is None:
                missing.add(key)
            else:
                definitions[key] = d
        return definitions.get(key)

    wanted: list[tuple[dict, str]] = []       # (site, role)
    for p in (patterns_doc or {}).get("patterns") or []:
        ok, _ = loopbench.qualify(p, lcfg)
        if not ok or p.get("engine") not in (engine,):
            continue
        for m in loopbench.qualifying_members(p):
            if (sites.get(m["site_id"]) or {}).get("engine") == engine:
                wanted.append((sites[m["site_id"]], "member"))
        for sid in (p.get("driver") or {}).get("site_ids") or []:
            if (sites.get(sid) or {}).get("engine") == engine:
                wanted.append((sites[sid], "driver"))
    readers: dict[str, list[str]] = {}
    for site, _role in wanted:
        for t in site.get("tables") or []:
            readers.setdefault(_bare(t), []).append(site.get("file") or "")
    candidates, seen = [], set()
    for site, role in wanted:
        if site["id"] in seen:
            continue
        seen.add(site["id"])
        tables = [_bare(t) for t in site.get("tables") or []]
        if not tables or any(table_def(t) is None for t in tables):
            continue
        cand, why = loopbench.synthesize(site, definitions, engine, inventory)
        if cand is None:
            continue
        cand.update(sql_from="code", loop_role=role, schema_only=True)
        candidates.append(cand)
    if not candidates:
        if missing:
            notes.append(f"no loop member could run on the repository's schema: {len(missing)} table(s) it reads have no definition")
        return None, None, notes
    used = {_bare(t) for c in candidates for t in c["tables"]}
    defs = [definitions[t] for t in sorted(used)]
    profile = {"engine": engine, "basis": "schema only, no agent", "tables": [schema_profile(d, inventory, engine, cfg) for d in defs]}
    by_table = {t["name"]: t for t in profile["tables"]}
    # every parameter's value on a few rows of the table it filters, so each statement selects rows
    from .rank import _columns
    for cand in candidates:
        values: dict[str, list[dict]] = {}
        for pname, where in (cand.get("synthesized") or {}).items():
            table = _bare(where["table"])
            col = where["column"]
            spec = next((c for c in by_table[table]["columns"] if c["name"].lower() == col.lower()), None)
            got = _columns(definitions[table]["create_sql"], table)
            line = next((v for k, v in (got[1] if got else {}).items() if k.lower() == col.lower()), "")
            typ = (line.split() + ["", ""])[1]
            value = _value_for(spec, typ)
            if value is None:
                # "qopt-": kept from before the rename (formerly qopt) so the generated rows stay the same
                value = f"qopt-{col}-1" if not re.search(r"INT|REAL|NUM|FLOA|DOUB", typ, re.I) else 1
                values.setdefault(table, []).append({"column": spec["name"] if spec else col, "value": value})
            cand["params"][pname] = value
        for table, vals in values.items():
            by_table[table]["fixtures"].append({"id": cand["finding"], "values": vals, "share": float(cfg["fixture_share"]),
                                                "min_rows": int(cfg["fixture_min_rows"]),
                                                "basis": "schema only: the statement's parameter values on a few rows"})
    rank = {"engine": engine, "engine_version": "", "candidates": candidates, "table_definitions": defs, "schema_only": True,
            "agent": {"runner": "", "model": "", "cost_usd": 0.0}, "shortlist": [], "rejected": []}
    notes.append(f"{len(candidates)} loop statement(s) on {len(defs)} table(s) of the repository's own schema, with data from the "
                 "columns alone (no agent): their loops are benchmarked, nothing else")
    return rank, copy.deepcopy(profile), notes
