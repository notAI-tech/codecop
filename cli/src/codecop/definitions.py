"""The table definitions a benchmark is built from: one per table, and complete for what its candidates read.

The rank agent assembles a definition per batch and trims the columns it does not need for the queries it saw, so
another batch's candidate can read a column no merged definition has (`column "total_count" does not exist` at
the baseline). And a definition is a trimmed copy of the real schema: "FKs/indexes omitted" leaves the sandbox
without the indexes the real database has, and a baseline then reads whole tables the real server reaches through an
index.

So before the sandbox is built:
  - a definition that holds several CREATE TABLE statements is split into one per table (split);
  - every column each candidate and variant reads (sqlglot, through aliases and subqueries) is checked against its
    table's definition; a missing one is taken, with its type, from the repository's own schema that discover parsed
    (inventory `tables`: CREATE TABLE and ALTER TABLE ... ADD COLUMN in migrations, ent's migrate/schema.go, ORM models);
  - a secondary index the repository's schema has and the definition does not is added (PostgreSQL);
  - a candidate whose missing column is in no schema at all is held back (`held_back`: definition_incomplete) with the
    column named, instead of failing on the server.

Nothing here needs a database."""

from __future__ import annotations

import copy
import re

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope

PARAM = re.compile(r"\{\s*\w+\s*:\s*[^{}]+\}")
# names a server answers whatever the table: row identity and part columns
PSEUDO = {"ctid", "xmin", "xmax", "cmin", "cmax", "oid", "tableoid", "_part", "_part_offset", "_partition_id", "_row_exists",
          "_part_index", "_part_uuid", "_partition_value", "_sample_factor", "_block_number", "_block_offset"}
CREATE_TABLE = re.compile(r"CREATE\s+(?:(?:GLOBAL\s+|LOCAL\s+)?(?:TEMP|TEMPORARY)\s+|UNLOGGED\s+|OR\s+REPLACE\s+)?TABLE\s+"
                          r"(?:IF\s+NOT\s+EXISTS\s+)?((?:[`\"]?[\w$]+[`\"]?\.)?[`\"]?[\w$]+[`\"]?)", re.I)
# Inventory column types from other dialects, as PostgreSQL takes them (the rest are written as they are)
PG_TYPES = {"datetime": "timestamp", "datetime64": "timestamp", "tinyint": "smallint", "mediumint": "integer", "int": "integer",
            "longtext": "text", "mediumtext": "text", "tinytext": "text", "string": "text", "blob": "bytea", "longblob": "bytea",
            "double": "double precision", "float": "real", "bool": "boolean", "json": "jsonb", "uuid": "uuid"}
DEFAULT_SETTINGS = {
    # add the secondary indexes the repository's schema has to the agent's definitions (PostgreSQL)
    "add_schema_indexes": True,
    # a unique index added from the schema is built as a plain index (true), or kept unique (false, the default: an
    # upsert's ON CONFLICT needs it, and the load drops generated rows that repeat its columns)
    "schema_unique_as_plain": False,
}


def settings_of(config: dict | None) -> dict:
    out = dict(DEFAULT_SETTINGS)
    for k, v in (config or {}).items():
        if k in DEFAULT_SETTINGS and isinstance(v, bool):
            out[k] = v
    return out


def _bare(name: str) -> str:
    return (name or "").replace('"', "").replace("`", "").split(".")[-1].lower()


def _statements(script: str, engine: str) -> list[str]:
    from .engines.pg_ddl import split_statements
    return split_statements(script) if engine == "postgres" else [s for s in re.split(r";\s*(?:\n|$)", script) if s.strip()]


# ---- one definition per table --------------------------------------------------------------------------------------

def split(definitions: list[dict], engine: str) -> tuple[list[dict], list[str]]:
    """Definitions with one CREATE TABLE each. A script that also creates other tables (the agent's `orders` that
    begins with a two-column `customers`) gives each of them a definition of its own, with the indexes and
    ALTERs that name it; the rest of the script (types, extensions) stays with the table the definition is named for.
    Returns (definitions, notes)."""
    out: list[dict] = []
    notes: list[str] = []
    for d in definitions:
        sql = d.get("create_sql") or ""
        if engine == "sqlite" and "'" in sql:
            from .engines.sqlite import sqlite_object_names
            sql = sqlite_object_names(sql)
            d = {**d, "create_sql": sql}
        if len(CREATE_TABLE.findall(sql)) < 2:
            out.append(d)
            continue
        own = _bare(d["name"])
        parts: dict[str, list[str]] = {}
        order: list[str] = []
        for stmt in _statements(sql, engine):
            m = CREATE_TABLE.match(stmt.strip())
            target = _bare(m.group(1)) if m else ""
            if not m:
                on = re.search(r"\bON\s+(?:ONLY\s+)?([`\"\w.]+)", stmt, re.I) if re.match(r"\s*CREATE\s+(?:UNIQUE\s+)?INDEX", stmt, re.I) \
                    else re.match(r"\s*ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?([`\"\w.]+)", stmt, re.I)
                target = _bare(on.group(1)) if on else own
            if target not in parts:
                parts[target] = []
                order.append(target)
            parts[target].append(stmt.strip())
        if own not in parts:
            out.append(d)
            continue
        for name in order:
            text = ";\n".join(parts[name])
            if name == own:
                out.append({**d, "create_sql": text})
            else:
                out.append({"name": name, "create_sql": text, "inferred": True,
                            "basis": f"split from the definition of {d['name']}, which also created it"})
        notes.append(f"{d['name']}: its script also created {', '.join(n for n in order if n != own)}; split into one definition per table")
    return out, notes


# ---- what a statement reads ----------------------------------------------------------------------------------------

def _parse(sql: str, engine: str):
    from .scenario_sql import dialect_of
    from .sqlglot_compat import parsable
    text = PARAM.sub("NULL", sql or "")
    text = parsable(text) if engine == "clickhouse" else text
    try:
        return sqlglot.parse_one(text, read=dialect_of(engine))
    except Exception:       # a statement the parser does not read is not checked
        return None


CATALOG_PREFIXES = ("system", "information_schema", "pg_catalog")


def sqlite_catalog(name: str) -> bool:
    """Built-in schema tables on an in-memory connection, without attached databases."""
    parts = name.lower().split(".")
    return (len(parts) == 1 or (len(parts) == 2 and parts[0] in ("main", "temp"))) and parts[-1] in {
        "sqlite_master", "sqlite_schema", "sqlite_temp_master", "sqlite_temp_schema"}


def tables_without_definition(sql: str, engine: str, defined: set[str]) -> list[str]:
    """The tables a statement reads that no definition in `defined` (bare names) builds: not its own CTEs, not the
    server's catalog (system.*, information_schema.*, pg_*), not a table function. [] when the statement does not parse."""
    tree = _parse(sql, engine)
    if tree is None:
        return []
    ctes = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
    out = []
    for t in tree.find_all(exp.Table):
        name = t.name
        if not name or not isinstance(t.this, exp.Identifier):
            continue                    # a table function (numbers(10), generate_series(...)), a subquery
        db = (t.db or "").lower()
        if engine == "sqlite" and sqlite_catalog(f"{db}.{name}" if db else name):
            continue
        if name.lower() in ctes or db in CATALOG_PREFIXES or name.lower().startswith("pg_") or name.lower() in ("one", "numbers", "dual"):
            continue
        if _bare(name) not in defined and name not in out:
            out.append(name)
    return out


def columns_read(sql: str, engine: str) -> tuple[dict[str, set[str]], dict[frozenset, set[str]]] | None:
    """(table -> columns read from it for certain, frozenset(tables) -> unqualified columns read from one of
    them), or None when the statement does not parse. A column named through an alias or a table is that table's; an
    unqualified one belongs to one of the tables of its scope (the parser's scopes are not always right about
    ClickHouse's `LIMIT n BY`, so the caller looks for it in every table of the statement)."""
    tree = _parse(sql, engine)
    if tree is None:
        return None
    sure: dict[str, set[str]] = {}
    either: dict[frozenset, set[str]] = {}
    try:
        scopes = traverse_scope(tree)
    except Exception:
        return None
    # names the statement itself defines (an alias anywhere, a CTE, a lambda's parameter, ClickHouse's `WITH 5 AS n`):
    # an unqualified column by such a name is not read from a table
    named = {a.alias.lower() for a in tree.find_all(exp.Alias) if a.alias}
    named |= {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
    # a table's alias (or name) used as a value is the whole row (`to_jsonb(row_data)`, `row_to_json(r)`), not a column
    named |= {t.alias_or_name.lower() for t in tree.find_all(exp.Table) if t.alias_or_name}
    # the columns a set-returning function or a VALUES list names (`unnest(x) AS item(value)`, `(VALUES ...) AS v(id)`),
    # and the alias of a function read as a value (`CROSS JOIN LATERAL jsonb_array_elements_text(f) AS domain`)
    for ta in tree.find_all(exp.TableAlias):
        named |= {c.name.lower() for c in ta.columns if getattr(c, "name", "")}
        if ta.name and not isinstance(ta.parent, exp.Table):
            named.add(ta.name.lower())
    for lam in tree.find_all(exp.Lambda):
        named |= {p.name.lower() for p in lam.expressions if getattr(p, "name", "")}
    for scope in scopes:
        tables = {alias: src for alias, src in scope.sources.items() if isinstance(src, exp.Table)}
        derived = [src for src in scope.sources.values() if not isinstance(src, exp.Table)]
        aliases = set()
        if isinstance(scope.expression, exp.Select):
            aliases = {p.alias_or_name.lower() for p in scope.expression.expressions if isinstance(p, exp.Alias)}
        for col in scope.columns:
            name = col.name
            if not name or isinstance(col.this, exp.Star) or _in_settings(col):
                continue
            if engine == "sqlite" and not col.table and name.startswith("$") and not col.this.args.get("quoted"):
                # SQLGlot models SQLite positional and named binds ($1, $tenant) as bare identifiers.
                continue
            if name.lower() in PSEUDO and not (engine == "sqlite" and name.lower() == "oid"):
                continue
            qual = col.table
            if qual:
                src = _find_source(scope, qual)
                if isinstance(src, exp.Table):
                    sure.setdefault(_bare(src.name), set()).add(name)
                continue
            if name.lower() in aliases or name.lower() in named:
                continue
            if tables:
                either.setdefault(frozenset(_bare(t.name) for t in tables.values()), set()).add(name)
    return sure, either


def _in_settings(col: exp.Column) -> bool:
    """A name in a SETTINGS clause (ClickHouse `SETTINGS max_threads = 1`) is a setting, not a column."""
    node, parent = col, col.parent
    while parent is not None:
        if isinstance(parent, (exp.Select, exp.Query)):
            return any(node is s or node in (s if isinstance(s, list) else [s]) for s in [parent.args.get("settings") or []])
        if isinstance(parent, exp.SettingsProperty):
            return True
        node, parent = parent, parent.parent
    return False


def _find_source(scope, alias: str):
    s = scope
    while s is not None:
        if alias in s.sources:
            return s.sources[alias]
        s = s.parent
    return None


# ---- definitions completed from the repository's schema ------------------------------------------------------------

def fts5_columns(d: dict) -> dict[str, bool]:
    """Writable columns of an ordinary FTS5 table and whether each is indexed.

    Options and hidden columns must never receive generated values. External-content and
    contentless indexes need a separate document source, so leave those unsupported.
    """
    from .engines.pg_ddl import _paren_list
    from .rank import DDL_NAME
    sql = d.get("create_sql") or ""
    if "fts5" not in sql.lower():
        return {}
    head = re.match(rf"\s*CREATE\s+VIRTUAL\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:main\.)?({DDL_NAME})\s+USING\s+fts5\s*\(",
                    sql, re.I)
    if not head or head[1].strip('`"[]').lower() != _bare(d["name"]):
        return {}
    columns = {}
    for arg in _paren_list(sql[head.end() - 1:]):
        if re.match(r"content\s*=", arg, re.I):
            return {}
        if re.match(r"\w+\s*=", arg):
            continue
        col = re.fullmatch(rf"({DDL_NAME}|'[^']+')(\s+UNINDEXED)?", arg, re.I)
        if not col:
            return {}
        columns[col[1].strip('`"[]' + "'")] = not col[2]
    return columns


def _def_columns(d: dict, engine: str) -> tuple[int, dict[str, str]] | None:
    from .rank import _columns
    return _columns(d.get("create_sql") or "", d["name"])


DEFAULT_SCHEMAS = ("public", "dbo", "main")


def _in_default_schema(name: str) -> bool:
    """`orders` or `public.orders`: the table an unqualified `orders` in a statement names (not `archive.orders`)."""
    parts = (name or "").replace('"', "").replace("`", "").split(".")
    return len(parts) < 2 or parts[-2].lower() in DEFAULT_SCHEMAS


def _schema_tables(inventory: dict | None) -> dict[str, dict]:
    """One table per bare name: a table outside tests before one in tests, then one in the default schema before a
    same-named one in another schema (a view's `archive.orders` does not stand for `orders`), then the
    one with more columns."""
    out: dict[str, dict] = {}

    def rank(t: dict) -> tuple:
        return (not t.get("test_only"), _in_default_schema(t.get("name") or ""), len(t.get("columns") or []))
    for t in (inventory or {}).get("tables") or []:
        name = _bare(t.get("name") or "")
        if not name or name.startswith("?"):
            continue
        seen = out.get(name)
        if seen is None or rank(t) > rank(seen):
            out[name] = t
    return out


def _pg_type(t: str) -> str:
    raw = (t or "").strip()
    base = re.sub(r"\(.*$", "", raw).strip().lower()
    if base in ("nullable", "lowcardinality"):
        inner = re.search(r"\((.*)\)", raw)
        return _pg_type(inner.group(1)) if inner else "text"
    if base in PG_TYPES:
        return PG_TYPES[base]
    if re.fullmatch(r"u?int\d+", base) or base in ("enum8", "enum16"):
        return "bigint" if base.startswith(("u", "int")) else "text"
    if base.startswith(("array", "map", "tuple")):
        return "text"
    return raw or "text"


def _add_columns(create_sql: str, table: str, adds: list[str]) -> str:
    """The script with `adds` (`name type` each) appended to the column list of `table`'s CREATE TABLE."""
    from .rank import _columns
    got = _columns(create_sql, table)
    if got is None:
        return create_sql
    end = got[0]
    return create_sql[:end].rstrip() + "".join(f",\n    {a}" for a in adds) + "\n" + create_sql[end:]


def _quote(name: str, engine: str) -> str:
    if re.fullmatch(r"[a-z_][a-z0-9_]*", name):
        return name
    return f"`{name}`" if engine == "clickhouse" else '"' + name.replace('"', '""') + '"'


def _index_statements(d: dict, schema: dict, cfg: dict) -> tuple[list[str], list[str]]:
    """CREATE INDEX statements for the schema's secondary indexes the definition does not have (by name, then by
    columns and predicate), and notes. Indexes on a column the definition lacks are left out."""
    from .engines.pg_ddl import parse_definition
    have = parse_definition(d.get("create_sql") or "", d["name"])
    names = {ix.name.lower() for ix in have.indexes}
    shapes = {(tuple(c.column.lower() for c in ix.columns), (ix.where or "").lower()) for ix in have.indexes}
    cols = {c.lower() for c in have.columns}
    out, notes = [], []
    for ix in schema.get("indexes") or []:
        icols = [c for c in ix.get("columns") or []]
        if not icols or not all(c.lower() in cols for c in icols):
            continue
        if ix.get("partial") and not ix.get("where"):
            notes.append(f"{ix.get('name') or ', '.join(icols)} is partial on a condition CodeCop cannot write as SQL; "
                         "left out (treated as serving no read)")
            continue
        if (ix.get("name") or "").lower() in names or (tuple(c.lower() for c in icols), (ix.get("where") or "").lower()) in shapes:
            continue
        unique = bool(ix.get("unique")) and not cfg["schema_unique_as_plain"]
        iname = ix.get("name") or f"{_bare(d['name'])}_{'_'.join(icols)}_idx"
        stmt = (f"CREATE {'UNIQUE ' if unique else ''}INDEX {_quote(iname, 'postgres')} ON {d['name']}"
                + (f" USING {ix['method']}" if ix.get("method") else "")
                + f" ({', '.join(_quote(c, 'postgres') for c in icols)})"
                + (f" INCLUDE ({', '.join(_quote(c, 'postgres') for c in ix['include'])})" if ix.get("include") else "")
                + (f" WHERE {ix['where']}" if ix.get("where") else ""))
        out.append(stmt)
        if ix.get("unique") and not unique:
            notes.append(f"{iname} is unique in the schema; added as a plain index (the generated rows are not made unique on it)")
    return out, notes


def _sqlite_index_drift(d: dict, table: dict, inventory: dict) -> str:
    """Don't let an agent add a model-only secondary index to a migration baseline."""
    from . import loopschema as ls
    from .engines.pg_ddl import split_statements
    if d.get("source") or d.get("migration_schema") or not _in_default_schema(d["name"]):
        return ""
    declared = {_bare(ix.get("name")) for ix in table.get("indexes") or [] if not ix.get("unique")}
    if not declared or not re.search(r"CREATE\s+INDEX", d.get("create_sql") or "", re.I):
        return ""
    name = _bare(d["name"])
    parts = split_statements(d["create_sql"])
    suspect = {stmt: _bare(m[1]) for stmt in parts if (m := ls.CREATE_INDEX.match(stmt))
               and _bare(m[2]) == name and _bare(m[1]) in declared and re.match(r"CREATE\s+INDEX", stmt, re.I)}
    if not suspect:
        return ""
    # Multiple stores, incomplete schemas and indexes installed outside
    # migrations make the deployed shape ambiguous. Keep the original then.
    creates = 0
    for site in inventory.get("call_sites") or []:
        if site.get("statement") not in ("ddl", "other", "unknown") or site.get("is_test"):
            continue
        for stmt in split_statements(site.get("sql") or ""):
            if (m := ls.CREATE_TABLE.match(stmt)) and _bare(m[1]) == name:
                creates += 1
            if (m := ls.CREATE_INDEX.match(stmt)) and _bare(m[2]) == name:
                suspect = {s: ix for s, ix in suspect.items() if ix != _bare(m[1])}
            if not suspect or creates > 1:
                return ""
    if creates != 1:
        return ""
    replay = ls.sqlite_definition(inventory, name)
    if not replay or not replay.get("migration_schema"):
        return ""
    cols = _def_columns(d, "sqlite")
    current = _def_columns(replay, "sqlite")
    if not cols or not current or set(map(str.lower, cols[1])) != set(map(str.lower, current[1])):
        return ""
    # A deployed index can have a different name from its ORM equivalent.
    # Keep the actual replayed indexes, including their predicates and ordering.
    kept = [stmt for stmt in parts if stmt not in suspect]
    present = {_bare(m[1]) for stmt in kept if (m := ls.CREATE_INDEX.match(stmt))}
    for stmt in split_statements(replay["create_sql"])[1:]:
        match = ls.CREATE_INDEX.match(stmt)
        if not match or _bare(match[2]) != name:
            return ""
        if _bare(match[1]) not in present:
            kept.append(stmt)
    d["create_sql"] = ";\n".join(kept)
    note = f"{d['name']}: omitted model indexes absent from SQLite migrations ({', '.join(sorted(suspect.values()))}). Verify deployed indexes."
    d["basis"] = ((d.get("basis") or "") + " " + note).strip()
    return note


def complete(rank: dict, inventory: dict | None, settings: dict | None = None) -> tuple[dict, dict]:
    """(rank with complete definitions, report). The report: {split, columns_added: [{table, column, type, from}],
    indexes_added: [{table, index, from}], held_back: [{finding, reason, detail}], notes}. Candidates are not changed
    except for `held_back` on the ones that still read a column no definition has."""
    cfg = settings_of(settings)
    engine = rank.get("engine") or "clickhouse"
    out = copy.deepcopy(rank)
    report: dict = {"split": [], "columns_added": [], "indexes_added": [], "held_back": [], "notes": []}
    defs, report["split"] = split(out.get("table_definitions") or [], engine)
    # a definition split out of another's script is kept only when no definition of its own exists
    seen: dict[str, dict] = {}
    for d in defs:
        key = _bare(d["name"])
        if key in seen and d.get("basis", "").startswith("split from"):
            continue
        if key in seen and seen[key].get("basis", "").startswith("split from"):
            seen[key] = d
            continue
        seen.setdefault(key, d)
    defs = list(seen.values())
    by_name = {_bare(d["name"]): d for d in defs}
    schema = _schema_tables(inventory)
    if engine == "sqlite" and inventory:
        for key, d in by_name.items():
            if note := _sqlite_index_drift(d, schema.get(key, {}), inventory):
                report["notes"].append(note)
    added_to: dict[str, list[str]] = {}

    declared: dict[str, set[str]] = {}

    def have(table: str) -> set[str]:
        if table not in declared:
            d = by_name.get(table)
            got = _def_columns(d, engine) if d else None
            cols = {c.lower() for c in (got[1] if got else {})}
            if engine == "sqlite" and got:
                tail = d["create_sql"][got[0] + 1:].partition(";")[0]
                if not re.search(r"\bWITHOUT\s+ROWID\b", tail, re.I):
                    cols.update(("rowid", "_rowid_", "oid"))
            elif engine == "sqlite" and d and (fts := fts5_columns(d)):
                cols.update(c.lower() for c in fts)
                cols.update(("rowid", "_rowid_", "oid", "rank", table))
            declared[table] = cols
        return declared[table] | {a.split(" ", 1)[0].lower().strip('"`') for a in added_to.get(table, [])}

    def recover(table: str, column: str) -> bool:
        t = schema.get(table)
        col = next((c for c in (t or {}).get("columns") or [] if c.get("name", "").lower() == column.lower()), None)
        if col is None or table not in by_name or by_name[table].get("source") == "real catalog" \
                or by_name[table].get("migration_schema") or (engine == "sqlite" and fts5_columns(by_name[table])):
            return False            # the real catalog's definition is exact: a column it lacks is not added
        typ = _pg_type(col.get("type") or "") if engine == "postgres" else (col.get("type") or "String")
        added_to.setdefault(table, []).append(f"{_quote(col['name'], engine)} {typ}")
        report["columns_added"].append({"table": by_name[table]["name"], "column": col["name"], "type": typ,
                                        "from": (t.get("defined_at") or [""])[0]})
        return True

    def unknown(text: str, setup: list[str]) -> list[str]:
        """The columns `text` (and the indexes `setup` builds) read that no definition has, after recovery."""
        missing: list[str] = []
        got = columns_read(text, engine)
        if got is not None:
            sure, either = got
            for table, cols in sure.items():
                if table not in by_name:
                    continue            # a table with no definition: the build says so, not this check
                for col in sorted(cols):
                    if col.lower() not in have(table) and not recover(table, col):
                        missing.append(f"{table}.{col}")
            every = {t for t in sure} | {t for ts in either for t in ts}
            for tables, cols in either.items():
                known = [t for t in tables if t in by_name]
                if len(known) != len(tables) or any(t not in by_name for t in every):
                    continue            # a table with no definition: the column may be its
                for col in sorted(cols):
                    if any(col.lower() in have(t) for t in every):
                        continue        # a column of some table the statement reads: not missing
                    if not any(recover(t, col) for t in sorted(known) if col.lower() in
                               {x.get("name", "").lower() for x in (schema.get(t) or {}).get("columns") or []}):
                        missing.append(f"{'|'.join(sorted(known))}.{col}")
        for stmt in setup if engine == "postgres" else []:
            from .engines.pg_ddl import parse_index
            ix = parse_index(stmt)
            if ix is None or _bare(ix.table) not in by_name:
                continue
            table = _bare(ix.table)
            for col in [c.column for c in ix.columns if c.column] + list(ix.include):
                if col.lower() not in have(table) and not recover(table, col):
                    missing.append(f"{table}.{col}")
        return list(dict.fromkeys(missing))

    def say(missing: list[str], what: str) -> str:
        tables = sorted({m.split(".")[0] for m in missing})
        known = [t for t in tables if t in schema]
        return (f"{what} reads {', '.join(missing)}, which neither the agent's definition nor the repository's schema has "
                f"({'the schema defines ' + ', '.join(known) + ' without it' if known else 'the repository defines no such table'})")

    built_views = set()
    if engine == "sqlite":
        from .sqlite_views import scripted
        built_views = set(scripted(defs))
    for c in out.get("candidates") or []:
        # recomputed every time: a candidate kept from an earlier rank must not keep a hold its definitions no longer give
        c.pop("held_back", None)
        for v in c.get("variants") or []:
            v.pop("held_back", None)
        absent = tables_without_definition(c.get("baseline_sql") or "", engine, set(by_name) | built_views)
        if absent and inventory:
            # a table no pull has and no agent defined, that the repository defines (migrations, DDL files, models):
            # built from the repository's definition (schema only), instead of holding the candidate back
            from .loopschema import definition as repo_definition
            for t in absent:
                d = repo_definition(inventory, t, engine)
                if d and _bare(d["name"]) not in by_name:
                    defs.append(d)
                    by_name[_bare(d["name"])] = d
                    report.setdefault("tables_from_repository", []).append({"table": d["name"], "basis": d.get("basis", "")})
            absent = tables_without_definition(c.get("baseline_sql") or "", engine, set(by_name) | built_views)
        if absent:
            # a table the statement reads that no definition builds: the baseline would fail with "relation does not
            # exist" on the server; said here, before anything is built
            detail = (f"the query reads {', '.join(absent)}, which no table definition builds (neither the agent's definitions "
                      "nor the pulled catalog has it)")
            c["held_back"] = {"reason": "definition_incomplete", "detail": detail, "tables": absent}
            report["held_back"].append({"finding": c.get("finding"), "reason": "definition_incomplete", "detail": detail})
            continue
        missing = unknown(c.get("baseline_sql") or "", [])
        if missing:
            detail = say(missing, "the query")
            c["held_back"] = {"reason": "definition_incomplete", "detail": detail, "columns": missing}
            report["held_back"].append({"finding": c.get("finding"), "reason": "definition_incomplete", "detail": detail})
        for i, v in enumerate(c.get("variants") or []):
            vmissing = unknown(v.get("sql") or "", v.get("setup_sql") or [])
            if vmissing:
                # the variant is not run: its baseline still is (bench_candidate records it as not run, with this)
                v["held_back"] = {"reason": "definition_incomplete", "detail": say(vmissing, f"variant {i + 1}"), "columns": vmissing}
                report.setdefault("variants_held_back", []).append({"finding": c.get("finding"), "variant": i + 1,
                                                                    "detail": v["held_back"]["detail"]})
    for table, adds in added_to.items():
        d = by_name[table]
        d["create_sql"] = _add_columns(d["create_sql"], d["name"], list(dict.fromkeys(adds)))
        d["inferred"] = True
        d["basis"] = (d.get("basis", "") + f" Completed: {len(set(adds))} column(s) a candidate reads, from the repository's schema.").strip()
    if engine == "postgres" and cfg["add_schema_indexes"]:
        used = {_bare(t) for c in out.get("candidates") or [] for t in c.get("tables") or []}
        for table in sorted(used):
            d, t = by_name.get(table), schema.get(table)
            if d is None or t is None or d.get("source") == "real catalog":
                continue
            stmts, notes = _index_statements(d, t, cfg)
            if stmts:
                d["create_sql"] = d["create_sql"].rstrip().rstrip(";") + ";\n" + ";\n".join(stmts)
                d["basis"] = (d.get("basis", "") + f" Completed: {len(stmts)} index(es) from the repository's schema.").strip()
                report["indexes_added"] += [{"table": d["name"], "index": s, "from": (t.get("defined_at") or [""])[0]} for s in stmts]
                report["notes"] += notes
    if engine == "postgres":
        _add_functions(out.get("candidates") or [], by_name, inventory, report)
    out["table_definitions"] = defs
    return out, {k: v for k, v in report.items() if v}


FUNCTION_CALL = re.compile(r'((?:"?\w+"?\.)?"?\w+"?)\s*\(')


def _add_functions(candidates: list[dict], by_name: dict[str, dict], inventory: dict | None, report: dict) -> None:
    """The repository's own LANGUAGE sql functions a candidate calls (inventory `sql_functions`, discover), created on the
    sandbox before the table that comes first in the candidate: without them the baseline failed with "function ... does
    not exist" (an expression index on one was left out too). Only schema-qualified calls or names the repository
    defines once; the definition goes ahead of the table's script, its schema created first."""
    funcs = {f["name"]: f for f in (inventory or {}).get("sql_functions") or [] if f.get("name") and f.get("sql")}
    if not funcs:
        return
    for c in candidates:
        texts = [c.get("baseline_sql") or ""] + [v.get("sql") or "" for v in c.get("variants") or []]
        called = {m.group(1).replace('"', "").lower() for t in texts for m in FUNCTION_CALL.finditer(t)}
        host = next((by_name[_bare(t)] for t in c.get("tables") or [] if _bare(t) in by_name), None)
        wanted = [funcs[n] for n in sorted(called) if n in funcs
                  and " ".join(funcs[n]["sql"].split())[:200] not in " ".join(((host or {}).get("create_sql") or "").split())]
        if not wanted or host is None:
            continue
        lead = []
        for f in wanted:
            if "." in f["name"]:
                lead.append(f'CREATE SCHEMA IF NOT EXISTS "{f["name"].split(".")[0]}"')
            lead.append(f["sql"].rstrip().rstrip(";"))
            report.setdefault("functions_added", []).append({"table": host["name"], "function": f["name"], "from": f["defined_at"]})
        host["create_sql"] = ";\n".join(lead) + ";\n" + host["create_sql"]
        host["basis"] = (host.get("basis", "") + f" Completed: {len(wanted)} SQL function(s) from the repository.").strip()
