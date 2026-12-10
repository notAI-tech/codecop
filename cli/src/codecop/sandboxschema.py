"""The sandbox schema for every statement of a repository, and whether each statement plans against it.

Built empty in a throwaway server (the scan's own sandbox image), from:
  1. every pulled database of the engine (db_catalog.json: every connection, every database a pull described), each
     table in its own database or schema, as production has it. ClickHouse: Shared*/Replicated* engines made local,
     TTL and storage settings left out, a materialized view kept as a table of its columns (what a SELECT from it
     reads), a view built after its tables, a dictionary or an engine whose definition the pull does not fetch built as
     a table of its columns. Every table is also reachable by its bare name from the session's database (the one the
     workload reads most, `realdb.facts.Facts.tables`), as the code names it.
  2. the repository's own definitions (migrations, DDL files, models: inventory `tables`) for a table no pull has.

A statement is then planned, never run: PostgreSQL `EXPLAIN` (a write too: EXPLAIN plans it without doing it),
ClickHouse `EXPLAIN PLAN` (an INSERT: its target exists and its SELECT plans). Its placeholders are typed from the
columns they are compared with (typedparams.bind), so a failure is the statement's, not a stand-in value's.

A site whose text is only a piece of a longer statement in the repository (the same text inside another site's
statement) is planned as that whole statement (`whole_of`): a piece is never sent alone.

Reasons a site stops here (coverage_reasons, stage `plans`): does_not_parse, does_not_plan, table_not_pulled (with the
schema or database a pull would need, named in `next`), piece_whole_not_found.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path

from . import typedparams as TP

KINDS = {"postgres": ("select", "insert", "update", "delete"), "clickhouse": ("select", "insert")}
RUNTIME_PART = re.compile(r"«[^»]*»|(?<![{\w$])\{[A-Za-z_]\w*\}(?!\})")
# a statement that is a clause, not a whole statement: it is a piece of one
PIECE_START = re.compile(r"^\s*(?:WHERE|AND|OR|ORDER\s+BY|GROUP\s+BY|LIMIT|OFFSET|HAVING|ON|SET|VALUES|JOIN|LEFT|INNER|UNION|,|\)|FROM)\b",
                         re.I)
MISSING_TABLE = (re.compile(r'relation "([^"]+)" does not exist', re.I),
                 re.compile(r"Table ([\w.`]+) does not exist|Unknown table expression identifier '([^']+)'|UNKNOWN_TABLE[^']*'?([\w.`]+)", re.I),
                 re.compile(r"Database ([\w`]+) does not exist|UNKNOWN_DATABASE", re.I))
PARSE_ERROR = re.compile(r"syntax error at or near|syntax error at end|SYNTAX_ERROR|Syntax error: failed|unterminated|Code: 62\.", re.I)
# a stand-in value of the wrong type: the next stand-in is tried (ClickHouse, untyped placeholders only)
STAND_IN_ERROR = re.compile(r"Cannot (?:parse|convert|read)|CANNOT_|ILLEGAL_TYPE|TYPE_MISMATCH|Illegal type|NO_COMMON_TYPE|no supertype|"
                            r"must be (?:an )?(?:array|integer|number|string)|must be array|Nullable|NULL|Array does not start", re.I)
STAND_INS = ("NULL", "''", "0", "'2026-01-01 00:00:00'", "[]", "'00000000-0000-4000-8000-000000000001'")


# ---- the tables ----------------------------------------------------------------------------------------------------

def _q_ch(name: str) -> str:
    return ".".join(f"`{p}`" for p in name.split("."))


def _ch_ddl(create_sql: str) -> str:
    from .engines.clickhouse import plain_engine
    from .realdb.facts import TTL_CLAUSE, SETTINGS_CLAUSE, KEEP_SETTINGS
    sql = plain_engine(create_sql.strip())
    sql = re.sub(r"\s+UUID\s+'[0-9a-f-]+'", "", sql, count=1, flags=re.I)
    sql = TTL_CLAUSE.sub("", sql)
    m = SETTINGS_CLAUSE.search(sql)
    if m:
        kept = [s.strip() for s in re.split(r",\s*(?=\w+\s*=)", m.group(1)) if s.strip().split("=")[0].strip() in KEEP_SETTINGS]
        sql = sql[:m.start()] + (" SETTINGS " + ", ".join(kept) if kept else "")
    return sql


def _ch_columns_table(full: str, columns: list[dict]) -> str:
    cols = ", ".join(f"`{c['name']}` {c['type']}" for c in columns if c.get("name") and c.get("type"))
    return f"CREATE TABLE {_q_ch(full)} ({cols}) ENGINE = MergeTree ORDER BY tuple()" if cols else ""


def build_clickhouse(sb, catalog: dict | None, inventory: dict | None, facts=None, names: set[str] | None = None, log=lambda s: None) -> dict:
    """Every pulled table in its own database, every bare name in the session's database, then the repository's tables
    no pull has. Returns {built, failed: [{table, error}], bare, repository, session_database}."""
    tables = [t for conn in ((catalog or {}).get("connections") or {}).values() if conn.get("engine") == "clickhouse"
              for t in conn.get("tables") or []]
    report: dict = {"built": 0, "failed": [], "bare": 0, "repository": 0, "repository_failed": []}
    for db in sorted({t.get("database") or "default" for t in tables}):
        sb.execute(f"CREATE DATABASE IF NOT EXISTS `{db}`")
    order = {"View": 2, "MaterializedView": 1}
    todo = sorted(tables, key=lambda t: order.get(t.get("engine", ""), 0))
    built: dict[str, dict] = {}
    for rnd in range(3):
        failed = []
        for t in todo:
            full = f"{t.get('database') or 'default'}.{t['name']}"
            eng = t.get("engine") or ""
            if eng == "View" and t.get("create_sql"):
                sql = re.sub(r"^\s*CREATE\s+VIEW\s+\S+", f"CREATE VIEW {_q_ch(full)}", t["create_sql"], count=1, flags=re.I)
            elif eng == "MaterializedView" or not t.get("create_sql") or not re.search(r"MergeTree|Log|Memory|Null|Join|Set|Buffer|Distributed|Merge",
                                                                                         eng or ""):
                sql = _ch_columns_table(full, t.get("columns") or [])
            else:
                sql = _ch_ddl(t["create_sql"])
                sql = re.sub(r"^(\s*CREATE\s+TABLE\s+)(?:IF\s+NOT\s+EXISTS\s+)?\S+", lambda m: m.group(1) + _q_ch(full), sql, count=1, flags=re.I)
                if re.search(r"ENGINE\s*=\s*(?:Distributed|Merge|Buffer)\b", sql):
                    sql = _ch_columns_table(full, t.get("columns") or [])
            try:
                if not sql:
                    raise ValueError("no columns")
                sb.execute(sql)
                built[full] = t
            except Exception as e:  # noqa: BLE001 - the server's error is the result
                if rnd == 2 and t.get("columns") and eng != "View":
                    try:
                        sb.execute(_ch_columns_table(full, t["columns"]))
                        built[full] = t
                        continue
                    except Exception as e2:  # noqa: BLE001
                        e = e2
                failed.append((t, str(e)[:300]))
        todo = [t for t, _ in failed]
        if not todo:
            break
    report["failed"] = [{"table": f"{t.get('database')}.{t['name']}", "error": err} for t, err in failed] if todo else []
    report["built"] = len(built)
    # bare names in the session's database: the one the workload reads (Facts.tables), else the most rows
    chosen = facts.tables("clickhouse") if facts is not None else {}
    session = sb.database
    by_bare: dict[str, str] = {}
    for full, t in built.items():
        bare = t["name"]
        pick = chosen.get(bare)
        if pick is not None and (pick.get("database") or "default") == full.split(".")[0]:
            by_bare[bare] = full
        else:
            by_bare.setdefault(bare, full)
    for bare, full in by_bare.items():
        if full.split(".")[0] == session:
            continue
        kind = built[full].get("engine")
        try:
            if kind == "View":
                sb.execute(f"CREATE VIEW IF NOT EXISTS `{session}`.`{bare}` AS SELECT * FROM {_q_ch(full)}")
            else:
                sb.execute(f"CREATE TABLE IF NOT EXISTS `{session}`.`{bare}` AS {_q_ch(full)}")
            report["bare"] += 1
        except Exception as e:  # noqa: BLE001
            report["failed"].append({"table": f"{session}.{bare}", "error": str(e)[:300]})
    # the repository's own tables no pull has
    have = {b.lower() for b in by_bare}
    from .loopschema import definition
    for t in (inventory or {}).get("tables") or []:
        bare = TP._bare(t.get("name") or "")
        if not bare or bare in have or t.get("test_only") or not t.get("engine") or "«" in (t.get("name") or ""):
            continue
        if names is not None and bare not in names:
            continue
        d = definition(inventory, t["name"].replace('"', "").replace("`", "").split(".")[-1], "clickhouse")
        if not d:
            continue
        try:
            sb.create_table(d)
            have.add(bare)
            report["repository"] += 1
            if t.get("schema_source") == "test_fixtures":
                report.setdefault("from_test_fixtures", []).append(bare)   # schema from the repository's test fixtures
        except Exception as e:  # noqa: BLE001
            report["repository_failed"].append({"table": bare, "error": str(e)[:300]})
    report["session_database"] = session
    return report


def build_postgres(sb, catalog: dict | None, inventory: dict | None, facts=None, names: set[str] | None = None, log=lambda s: None) -> dict:
    """Every pulled table (every connection: every database a pull read) in its schema, then the repository's tables no
    pull has. Returns {built, failed, repository, repository_failed}."""
    from .realdb.postgres import quote_created_table
    from .loopschema import postgres_definition
    report: dict = {"built": 0, "failed": [], "repository": 0, "repository_failed": []}
    for ext in ("pg_trgm", "uuid-ossp", "pgcrypto", "citext", "btree_gin", "btree_gist", "hstore", "vector", "ltree"):
        sb._extension(ext)
    have: set[str] = set()
    for conn in ((catalog or {}).get("connections") or {}).values():
        if conn.get("engine") != "postgres":
            continue
        for t in conn.get("tables") or []:
            if not t.get("create_sql") or t.get("is_partition"):
                continue
            schema = t.get("schema") or "public"
            key = f"{schema}.{t['name']}".lower()
            if key in have:
                continue
            sql = quote_created_table(t["create_sql"])
            name = t["name"] if schema == "public" else f"{schema}.{t['name']}"
            if schema != "public" and not re.search(rf"TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?\"?{re.escape(schema)}\"?\.", sql, re.I):
                sql = re.sub(r"^(\s*CREATE\s+(?:UNLOGGED\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?)", rf'\1"{schema}".', sql, count=1, flags=re.I)
            err = _pg_script(sb, sql, schema, name)
            if err:
                report["failed"].append({"table": key, "error": err[:300]})
            else:
                have.add(key)
                report["built"] += 1
    for t in (inventory or {}).get("tables") or []:
        raw = (t.get("name") or "").replace('"', "").replace("`", "")
        if not raw or t.get("test_only") or t.get("engine") or "«" in raw or raw.startswith("?"):
            continue
        key = raw.lower() if "." in raw else f"public.{raw.lower()}"
        if key in have or (names is not None and TP._bare(raw) not in names):
            continue
        d = postgres_definition(inventory, raw)
        if not d:
            continue
        exact = d["name"]
        # the keys the repository declares stay keys here: an ON CONFLICT names them (the data load builds them plain)
        pk = [c.strip().strip('"`') for c in re.split(r"\s*,\s*", t.get("primary_key") or "") if c.strip()]
        uniques = [pk] if len(pk) > 1 else []
        uniques += [ix["columns"] for ix in t.get("indexes") or [] if ix.get("unique") and ix.get("columns") and not ix.get("partial")]
        script = d["create_sql"]
        for cols in uniques:
            script += ";\nCREATE UNIQUE INDEX ON " + _pg_name(exact) + " (" + ", ".join(_pg_name(c) for c in cols) + ")"
        err = _pg_script(sb, script, exact.split(".")[0] if "." in exact else "public", exact)
        if err:
            report["repository_failed"].append({"table": key, "error": err[:300]})
        else:
            have.add(key)
            report["repository"] += 1
            if t.get("schema_source") == "test_fixtures":
                report.setdefault("from_test_fixtures", []).append(key)    # schema from the repository's test fixtures
    for f in (inventory or {}).get("sql_functions") or []:
        if f.get("name") and f.get("sql"):
            if "." in f["name"]:
                sb._try(f'CREATE SCHEMA IF NOT EXISTS "{f["name"].split(".")[0]}"')
            if not sb._try(f["sql"]):
                report["functions"] = report.get("functions", 0) + 1
    report["tables"] = sorted(have)
    return report


def _pg_name(name: str) -> str:
    return ".".join('"' + p.replace('"', "") + '"' for p in name.replace('"', "").split("."))


def _pg_script(sb, script: str, schema: str, table: str) -> str:
    """Run a table's definition as written, keys and unique constraints kept (a statement's ON CONFLICT plans against
    them); foreign keys and checks left out (the referenced table may be built later). "" or the CREATE TABLE's error."""
    from .engines.pg_ddl import split_statements, statement_kind
    if schema and schema != "public":
        sb._try(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
    for stmt in split_statements(script):
        kind = statement_kind(stmt)
        if kind == "table":
            stmt = re.sub(r",\s*(?:CONSTRAINT\s+\S+\s+)?FOREIGN\s+KEY\s*\([^)]*\)\s*REFERENCES\s+[^,()]+(?:\([^)]*\))?(?:\s+ON\s+\w+\s+(?:NO\s+ACTION|SET\s+NULL|SET\s+DEFAULT|\w+))*(?:\s+(?:NOT\s+)?DEFERRABLE)?(?:\s+INITIALLY\s+\w+)?",
                          "", stmt, flags=re.I)
            stmt = re.sub(r"\s+REFERENCES\s+[\w.\"]+\s*(?:\([^)]*\))?(?:\s+ON\s+(?:DELETE|UPDATE)\s+(?:NO\s+ACTION|SET\s+NULL|SET\s+DEFAULT|CASCADE|RESTRICT))*",
                          "", stmt, flags=re.I)
            stmt = re.sub(r"^(\s*CREATE\s+)(?:UNLOGGED\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?", r"\1TABLE IF NOT EXISTS ", stmt, count=1, flags=re.I)
            err = sb._run_ddl(stmt, table)
            if err:
                # keys or a clause the server refuses: the table as the data load builds it
                try:
                    sb.create_table({"name": table, "create_sql": script})
                    return ""
                except Exception as e:  # noqa: BLE001
                    return str(e)
        elif kind in ("unique_index", "index", "type", "schema", "sequence", "function", "extension"):
            sb._run_ddl(re.sub(r"\bCONCURRENTLY\s+", "", stmt, count=1, flags=re.I), table)
    return ""


def columns_of(engine: str, catalog: dict | None, inventory: dict | None) -> dict[str, dict[str, str]]:
    """Every table's columns and types: the real catalog first, then the repository's definitions."""
    return TP.merged_columns(TP.columns_from_catalog(catalog, engine), TP.columns_from_inventory(inventory, engine))


# ---- the statements ------------------------------------------------------------------------------------------------

def kind_of(sql: str) -> str:
    m = re.match(r"\s*(?:--[^\n]*\n\s*|/\*.*?\*/\s*)*\(?\s*(\w+)", sql or "", re.S)
    w = (m.group(1) if m else "").upper()
    return {"SELECT": "select", "WITH": "select", "INSERT": "insert", "UPDATE": "update", "DELETE": "delete", "MERGE": "merge",
            "VALUES": "select"}.get(w, "other")


def pieces(sites: list[dict]) -> dict[str, dict]:
    """site id -> the site whose statement holds this site's whole text (the shortest such), for a site whose text is
    only a piece: a clause (WHERE ..., AND ...), or a SELECT/INSERT found inside a longer statement of another site
    of the same file first, then of the repository."""
    def norm(s: str) -> str:
        return re.sub(r"\s+", " ", RUNTIME_PART.sub(" ", s or "")).strip().lower()
    texts = [(s, norm(s.get("sql") or "")) for s in sites if s.get("sql")]
    out: dict[str, dict] = {}
    longer = sorted(texts, key=lambda x: len(x[1]))
    for s, t in texts:
        if len(t) < 12:
            continue
        hosts = [(h, ht) for h, ht in longer if h is not s and len(ht) > len(t) + 8 and t in ht and kind_of(h.get("sql") or "") != "other"]
        if not hosts:
            continue
        same = [h for h, _ in hosts if h.get("file") == s.get("file")]
        out[s["id"]] = (same or [h for h, _ in hosts])[0]
    return out


def has_runtime_part(sql: str) -> bool:
    """A «part» discover marked, or a format slot `{name}` (no type: not a ClickHouse parameter) outside strings and
    comments: text the code fills at run time (Rust format!, Python str.format), so not a statement yet."""
    from .engines.base import QUOTED
    return bool(RUNTIME_PART.search(QUOTED.sub(" ", sql or "")))


def cte_bodies(sites: list[dict]) -> dict[str, dict]:
    """name -> {text: `name AS (...)`, site}: every WITH definition in the repository's statements (a CTE written at
    the start of a text, after WITH, or after a comma), with its parenthesised body."""
    out: dict[str, dict] = {}
    for st in sites:
        sql = st.get("sql") or ""
        for m in re.finditer(r"(?:^\s*|\bWITH\s+|,\s*)([A-Za-z_]\w*)\s+AS\s*\(", sql, re.I | re.M):
            name = m.group(1).lower()
            if name in out or name in ("select", "with"):
                continue
            depth, i = 0, m.end() - 1
            while i < len(sql):
                if sql[i] == "(":
                    depth += 1
                elif sql[i] == ")":
                    depth -= 1
                    if depth == 0:
                        break
                i += 1
            if depth == 0 and i < len(sql):
                out[name] = {"text": sql[m.start(1):i + 1], "site": st}
    return out


def statement_sites(inventory: dict, engine: str) -> list[dict]:
    """The non-test query and write sites of the engine whose statement text is known."""
    out = []
    for s in inventory.get("call_sites") or []:
        if s.get("is_test") or s.get("engine") != engine or not (s.get("sql") or "").strip():
            continue
        if s.get("statement") not in ("select", "insert", "update", "delete"):
            continue
        out.append(s)
    return out


def _error_class(err: str) -> str:
    from .blockers import error_class
    return error_class(err, "")


def plan(sb, engine: str, sql: str, columns: dict[str, dict[str, str]], values=None) -> dict:
    """{planned: bool | None, kind, error, typed: Bound.to_dict()} for one statement. None: not a kind that plans here."""
    k = kind_of(sql)
    if k not in KINDS[engine]:
        return {"planned": None, "kind": k, "error": ""}
    b = TP.bind(sql.strip().rstrip(";"), engine, columns, values)
    text = re.sub(r"\s+FORMAT\s+\w+\s*$", "", b.sql.strip().rstrip(";"), flags=re.I)
    try:
        if engine == "postgres":
            _pg_plan(sb, text, b)
        elif k == "select":
            _ch_try(sb, "EXPLAIN PLAN ", text, b)
        else:
            m = re.match(r"\s*INSERT\s+INTO\s+(?:TABLE\s+)?(?P<t>(?:`[^`]+`|[\w.])+)", text, re.I)
            if not m:
                raise RuntimeError("INSERT with no target table")
            target = m.group("t").replace("`", "")
            got = sb.rows("SELECT count() AS n FROM system.tables WHERE database = {d:String} AND name = {t:String}",
                          {"d": target.split(".")[0] if "." in target else sb.database, "t": target.split(".")[-1]})
            if not got or int(got[0]["n"]) == 0:
                raise RuntimeError(f"UNKNOWN_TABLE: Table {target} does not exist")
            sel = re.search(r"\b(SELECT|WITH)\b.*", text, re.S | re.I)
            if sel and not re.search(r"\bVALUES\b", text[:sel.start()], re.I):
                _ch_try(sb, "EXPLAIN PLAN ", sel.group(0), b)
    except Exception as e:  # noqa: BLE001 - the server's message is the result
        return {"planned": False, "kind": k, "error": str(e)[:400], "typed": b.to_dict()}
    return {"planned": True, "kind": k, "error": "", "typed": b.to_dict()}


def _ch_try(sb, head: str, text: str, b) -> None:
    """EXPLAIN with the typed parameters; a placeholder no rule typed is written as a stand-in literal, tried in turn
    (NULL, '', 0, a time, [], a uuid) while the server's error is about that value's type. When the typed values
    themselves are refused for their type, every placeholder the code did not type itself is tried as a stand-in."""
    try:
        _ch_stand_ins(sb, head, text, b.params, set(b.untyped))
    except Exception as e:  # noqa: BLE001
        loose = {k for k, v in b.basis.items() if v != "declared"}
        if not STAND_IN_ERROR.search(str(e)) or loose <= set(b.untyped):
            raise
        _ch_stand_ins(sb, head, text, b.params, loose)


def _ch_stand_ins(sb, head: str, text: str, values: dict, untyped: set) -> None:
    if not untyped:
        sb.execute(head + text, values)
        return
    params = {k: v for k, v in values.items() if k not in untyped}
    last = None
    for stand in STAND_INS:
        sql = re.sub(r"\{(\w+):[^{}]+\}", lambda m: stand if m.group(1) in untyped else m.group(0), text)
        try:
            sb.execute(head + sql, params)
            return
        except Exception as e:  # noqa: BLE001
            last = e
            if not STAND_IN_ERROR.search(str(e)):
                raise
    raise last


def _pg_plan(sb, text: str, b) -> None:
    """PREPARE with every placeholder a `$n` the server types from its context (as the code's driver sends it); only when
    the server cannot ("could not determine data type") are the typed ones declared."""
    order: list[str] = []

    def dollar(m: re.Match) -> str:
        if m.group(1) not in order:
            order.append(m.group(1))
        cast = f"::{m.group(2)}" if b.basis.get(m.group(1)) == "cast" else ""
        return f"${order.index(m.group(1)) + 1}{cast}"
    sql = re.sub(r"\{(\w+):([^{}]+)\}", dollar, text)
    try:
        sb._psql(f"PREPARE codecop_plan AS {sql};\nDEALLOCATE codecop_plan;")
    except Exception as e:  # noqa: BLE001
        if "could not determine data type" not in str(e) and "is of type" not in str(e) and "operator is not unique" not in str(e):
            raise
        types = [b.types.get(n, "unknown") if n not in b.untyped else "unknown" for n in order]
        sb._psql(f"PREPARE codecop_plan ({', '.join(types)}) AS {sql};\nDEALLOCATE codecop_plan;")


def reason_of(result: dict, sql: str, known: set[str], ctes: set[str] = frozenset()) -> tuple[str, dict]:
    """(coverage reason code, evidence) for a statement that did not plan."""
    err = result.get("error") or ""
    if PARSE_ERROR.search(err):
        return "does_not_parse", {"error_class": _error_class(err)}
    for rx in MISSING_TABLE:
        m = rx.search(err)
        if m:
            name = next((g for g in m.groups() if g), "") if m.groups() else ""
            name = name.replace("`", "").replace('"', "")
            bare = name.split(".")[-1].lower()
            if bare and bare in ctes:
                return "piece_whole_not_found", {"cte": bare}
            if bare and bare not in known:
                qual = name.split(".")[0] if "." in name else ""
                return "table_not_pulled", {"table": name, "next": ("codecop db pull --database <the database that holds "
                                                                    f"{qual + '.' if qual else ''}{bare}>")}
            return "does_not_plan", {"error_class": _error_class(err), "table": name}
    return "does_not_plan", {"error_class": _error_class(err)}


def schema_inventory(inventory: dict, others: list[dict] | None) -> dict:
    """The repository's table definitions, then those of the organisation's other repositories that share its databases
    (a table one service migrates and another reads): the repository's own win for a name both define."""
    if not others:
        return inventory
    tables = list(inventory.get("tables") or [])
    for o in others:
        tables += [{**t, "defined_in_other_repository": True} for t in o.get("tables") or []]
    return {**inventory, "tables": tables}


def check(sb, engine: str, inventory: dict, catalog: dict | None, facts=None, log=lambda s: None, values=None,
          others: list[dict] | None = None) -> dict:
    """Build the schema, plan every site's statement (a piece as its whole). Returns {build, sites: {id: result}, totals}.
    `others`: inventories of the organisation's other repositories whose tables this one's statements may read."""
    schema_inv = schema_inventory(inventory, others)
    build = (build_postgres if engine == "postgres" else build_clickhouse)(sb, catalog, schema_inv, facts, log=log)
    columns = columns_of(engine, catalog, schema_inv)
    known = set(columns)
    sites = statement_sites(inventory, engine)
    whole = pieces(sites)
    # names a WITH clause of some statement of the repository defines (`name AS (`): never tables to pull
    ctes = cte_bodies([x for x in inventory.get("call_sites") or [] if x.get("engine") == engine and x.get("sql") and not x.get("is_test")])
    cache: dict[str, dict] = {}
    results: dict[str, dict] = {}
    for s in sites:
        sql = s["sql"]
        if has_runtime_part(sql):
            results[s["id"]] = {"planned": None, "reason": "run_time_parts"}
            continue
        host = whole.get(s["id"])
        clause = bool(PIECE_START.match(sql))
        if not clause and kind_of(sql) not in KINDS[engine]:
            results[s["id"]] = {"planned": None, "kind": kind_of(sql)}    # ALTER ... DELETE, a mutation: not planned here
            continue
        if clause and host is None:
            results[s["id"]] = {"planned": False, "reason": "piece_whole_not_found"}
            continue
        r = None
        if not clause:
            r = cache.get(sql)
            if r is None:
                r = cache[sql] = plan(sb, engine, sql, columns, values)
            if r["planned"] is not False:
                host = None             # it plans on its own: a statement, not a piece
        text = sql
        if host is not None:
            # a clause, or a statement that fails alone and whose text sits inside a longer one: planned as that whole
            text = host["sql"]
            if has_runtime_part(text):
                results[s["id"]] = {"planned": None, "reason": "run_time_parts", "whole_of": host["id"]}
                continue
            r = cache.get(text)
            if r is None:
                r = cache[text] = plan(sb, engine, text, columns, values)
        out = {k: v for k, v in r.items() if k != "typed"}
        out["untyped"] = (r.get("typed") or {}).get("untyped") or []
        if host is not None:
            out["whole_of"] = host["id"]
        if r["planned"] is False and host is None:
            # a statement over a WITH name another site of the repository defines (a shared CTE file or constant the code
            # puts in front of it): planned with that definition in front, as the code sends it
            m = re.search(r"Unknown table expression identifier '([^']+)'|relation \"([^\"]+)\" does not exist", r.get("error") or "")
            name = (m.group(1) or m.group(2)).lower() if m else ""
            if name in ctes and ctes[name]["site"] is not s:
                lead = ctes[name]
                joined = f"WITH {lead['text']}\n" + (re.sub(r"^\s*WITH\s+", ", ", sql, count=1, flags=re.I) if re.match(r"\s*WITH\b", sql, re.I) else sql)
                if re.match(r"\s*WITH\b", sql, re.I):
                    joined = f"WITH {lead['text']}" + re.sub(r"^\s*WITH\s+", ",\n", sql, count=1, flags=re.I)
                r2 = cache.get(joined) or plan(sb, engine, joined, columns, values)
                cache[joined] = r2
                if r2["planned"]:
                    r, text = r2, joined
                    out = {k: v for k, v in r.items() if k != "typed"}
                    out["whole_of"] = lead["site"]["id"]
                    out["assembled"] = f"WITH {name} from {lead['site'].get('file')}:{lead['site'].get('line')}"
        if r["planned"] is False:
            out["reason"], ev = reason_of(r, text, known, set(ctes))
            out.update(ev)
        results[s["id"]] = out
    tot = Counter()
    for r in results.values():
        tot["sites"] += 1
        if r.get("planned") is None and r.get("reason") == "run_time_parts":
            tot["run_time_parts"] += 1
        elif r.get("planned") is None:
            tot["not_planned_kind"] += 1
        elif r["planned"]:
            tot["planned"] += 1
        else:
            tot["failed"] += 1
            tot["reason:" + r.get("reason", "")] += 1
    return {"engine": engine, "build": build, "totals": dict(tot), "sites": results}


def mark(inventory: dict, result: dict) -> int:
    """Puts each site's outcome on the inventory (`site["plan"]`, read by coverage.py). Returns sites marked."""
    n = 0
    by_id = result.get("sites") or {}
    for s in inventory.get("call_sites") or []:
        r = by_id.get(s.get("id"))
        if r is None or r.get("planned") is None:
            continue
        s["plan"] = {"ok": bool(r["planned"]), **({"reason": r["reason"]} if not r["planned"] else {}),
                     **({"whole_of": r["whole_of"]} if r.get("whole_of") else {}),
                     **({"next": r["next"]} if r.get("next") else {})}
        n += 1
    return n


def write(out_dir: Path, result: dict) -> Path:
    path = Path(out_dir) / f"schema_check_{result['engine']}.json"
    path.write_text(json.dumps(result, indent=1, default=str))
    return path
