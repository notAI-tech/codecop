"""The whole-repository baseline pass: one measured baseline for every valid SELECT of an engine, with no agent.

Until now the sandbox measured only what the agent ranked (the top statements of a run), so most statements ended
"nothing to gain" on the agent's word or were never asked about. This pass makes a bench candidate of every SELECT of
the engine whose text the code holds (literal, constant, SQL file, an ORM call discover translated), one per distinct
statement (sql_hash), labelled `B-<hash>`:

  text          the code's statement as loopbench.member_text reads it (driver placeholders become `$n`; an ORM's
                «value» slots become parameters; any other run-time part leaves the statement out, with the reason)
  parameters    each placeholder typed by what it stands beside (typed_sql): a column it is compared with (its type from
                the table's definition), a list (`IN (?)`, `= ANY($1)`), LIMIT / OFFSET, a pattern (LIKE), the code's
                own cast (`$1::uuid`). The values are chosen so the statement returns rows: an equality's value is put on
                a few rows of the table it filters (a fixture), a time range spans the generated data
  definitions   the real catalog's (when a database was pulled), else the repository's own (loopschema.definition)
  data profile  the agent's (profile.json) where it describes the table, else the catalog's (catalog_profile, when
                pulled), else one from the columns alone (loopschema.schema_profile); every one labelled with its basis

Every statement first goes through the plan gate (plangate.py): planned, not run, against the sandbox schema. One that
does not plan is not measured and keeps a typed reason. The bench then measures the rest at the small scale with the
rules' and advisors' variants (bench.py), and blockers.py gives each its outcome as for any candidate: at the engine's
floor -> "nothing to gain, measured"; a variant verified -> "fixed"; measured with no variant that reads less -> "needs
another fix". The agent is asked afterwards, by heat and inside the budget, only about statements the pass left open.

Settings under `[baseline]` in codecop.toml (DEFAULTS). Nothing here starts a sandbox, calls an agent or reads the network.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections import Counter
from pathlib import Path

from . import baseline_lists, optionals

FILE = "baseline.json"
SCHEMA_VERSION = 1
PREFIX = "B-"
DEFAULTS = {
    "enabled": True,          # the pass runs in every scan (false: the agent's ranked statements only, as before)
    "scales": "0.1",          # fractions of max_rows the pass measures at (the small scale)
    "max_rows": 500_000,      # the largest table the pass builds is scales x this (the proofs after it keep --max-rows)
    "runs": 1,                # timed runs per statement after the warm-up (verdicts are taken on rows and bytes read)
    "fit_rounds": 1,          # with a pull: corrections of the data towards production (bench --fit-rounds)
    "max_statements": 0,      # 0: every statement; else at most this many, hottest first (a setting, never a silent cap)
    "limit_value": 100,       # the value a LIMIT placeholder is run with
    "offset_value": 0,        # ... and an OFFSET placeholder
    "in_list_size": 10,       # the values a list parameter (`IN ?`, `IN (:ids)`, `= ANY($1)`, an ORM's IN list) is run with
    "include_tooling": True,  # scripts and tooling are in the denominator: measured too
    "family_variants": 3,
    "advisor_measured_per_suggestion": 10,     # ... and the statements measured with each of them (served first)
    "advisor_seconds": 600,   # the PostgreSQL advisor's bench time in the pass, at most ([advisor] max_bench_seconds wins)
    "advisor_indexes_per_table": 8,   # the PostgreSQL advisor's indexes per table in the pass (each is built and measured
                                      # with its insert side; a slot per filter column no index leads with comes first);
                                      # [advisor] max_indexes_per_table, when set, wins     # variants of a statement family (families.json) baselined per run-time-built site, best first
    "time_low": "2000-01-01 00:00:00",     # a lower time bound: every generated row is after it
    "time_high": "2099-01-01 00:00:00",    # an upper time bound: every generated row is before it
    "usage_definitions": True,             # a table the repository never defines, assembled from the statements that use it
    "usage_engines": "clickhouse,postgres,sqlite",   # ... for these engines (comma-separated): usageschema.py
    "plan_repair_rounds": 24,  # repairs of the assembled schema or a stand-in per statement that does not plan (planrepair.py; 0 = off)
}
# The reasons a statement of the engine is not measured by the pass, in the report's wording (the shared list in
# blockers.py has the outcome codes; these say which stage stopped it). One per statement.
SKIP_REASONS = ("no_statement_text", "does_not_parse", "run_time_parts_in_text", "parameter_not_typed", "no_table_definition",
                "covered_by_agent")


def settings_of(config: dict | None) -> dict:
    out = dict(DEFAULTS)
    for k, v in (config or {}).items():
        if k not in DEFAULTS:
            continue
        want = type(DEFAULTS[k])
        if want is bool and isinstance(v, bool):
            out[k] = v
        elif want is int and isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
            out[k] = int(v)
        elif want is str and isinstance(v, (str, int, float)) and not isinstance(v, bool):
            out[k] = str(v)
    return out


def statement_title(sql: str, tables: list[str], site: dict) -> str:
    """What the statement is, for a candidate no agent named: "Read of inbox in findRelated" (never "Baseline of file:line")."""
    verb = {"select": "Read", "with": "Read", "insert": "Insert into", "update": "Update of", "delete": "Delete from"}.get(
        (sql.split(None, 1) or [""])[0].lower(), "Statement on")
    names = ", ".join(str(t).split(".")[-1].strip('"') for t in tables[:3]) or "a table"
    where = str(site.get("symbol") or "").split(".")[-1] or f"{str(site.get('file', '')).split('/')[-1]}:{site.get('line', 0)}"
    return f"{verb}{' of' if verb == 'Read' else ''} {names} in {where}"[:200]


def label(sql_hash: str) -> str:
    return PREFIX + str(sql_hash or "")[:10]


def is_baseline(finding: str | None) -> bool:
    return str(finding or "").startswith(PREFIX)


def _bare(name: str) -> str:
    return re.sub(r"[`\"\[\]]", "", name or "").split(".")[-1].lower()


def _role(site: dict) -> str:
    from .rank import site_role          # the path decides for migrations, seeds and backfills (they run once)
    r = site_role(site)
    return "" if r == "unknown" and not site.get("role") else r


def _is_test(site: dict) -> bool:
    return bool(site.get("is_test")) or _role(site) == "test"


# ---------------------------------------------------------------------------- which statements

def family_sites(inventory: dict, families: dict | None, engine: str, cfg: dict) -> list[dict]:
    """The variants of the statement families (families/) of this engine's run-time-built sites, as call
    sites of their own: the family's site with one variant's text (best first, at most `family_variants` a site), so
    the pass baselines them like any statement. Each keeps `family_variant` (the variant's id)."""
    if not families:
        return []
    from .sqlinfo import analyze
    by_id = {str(s.get("id")): s for s in (inventory or {}).get("call_sites") or []}
    out = []
    for sid, fam in families.items():
        site = by_id.get(str(sid))
        if site is None or _is_test(site) or (site.get("engine") or (fam.get("site") or {}).get("engine") or "") != engine:
            continue
        n = 0
        for v in fam.get("variants") or []:
            if n >= int(cfg["family_variants"]):
                break
            sql = v.get("sql") or ""
            if not sql.strip() or "«" in sql:
                continue
            info = analyze(sql, engine, bool(site.get("in_loop")))
            if info.kind != "select":
                continue
            n += 1
            out.append({**site, "sql": sql, "resolution": "literal", "parse_ok": bool(info.parse_ok) or True, "statement": "select",
                        "engine": engine, "tables": list(info.tables or site.get("tables") or []),
                        "sql_hash": "f" + str(v.get("id") or info.sql_hash), "family_variant": v.get("id"),
                        **({"orm_lists": True} if site.get("resolution") == "orm" else {})})
    return out


def statements(inventory: dict, engine: str, cfg: dict, families: dict | None = None) -> tuple[list[dict], dict[str, str]]:
    """(groups, skipped): every distinct SELECT text of the engine as {sql_hash, site, site_ids}, the call site with the
    most evidence first; and the call-site id -> reason of each SELECT site of the engine that is not a group. The
    variants of statement families count as statements of their sites (family_sites)."""
    groups: dict[str, dict] = {}
    skipped: dict[str, str] = {}
    fam = family_sites(inventory, families, engine, cfg)
    fam_ids = {str(s.get("id")) for s in fam}
    for s in ((inventory or {}).get("call_sites") or []) + fam:
        if not s.get("family_variant") and str(s.get("id")) in fam_ids:
            continue            # its family's variants stand for it
        if _is_test(s) or (s.get("engine") or "") != engine or s.get("statement") != "select":
            continue
        if _role(s) == "migration" or not cfg.get("include_tooling") and _role(s) in ("tooling", "script"):
            continue
        sid = str(s.get("id") or "")
        if not (s.get("sql") or "").strip():
            skipped[sid] = "no_statement_text"
            continue
        if not s.get("parse_ok"):
            skipped[sid] = "does_not_parse"
            continue
        h = s.get("sql_hash") or hashlib.sha1((s.get("sql") or "").encode()).hexdigest()[:16]
        g = groups.get(h)
        if g is None:
            groups[h] = {"sql_hash": h, "site": s, "site_ids": [sid]}
        else:
            g["site_ids"].append(sid)
            if _rank_site(s) > _rank_site(g["site"]):
                g["site"] = s
    return list(groups.values()), skipped


IDENT_PARAM = re.compile(r"\{\s*([A-Za-z_]\w*)\s*:\s*Identifier\s*\}")
CTE_NAME = re.compile(r"(?:\bWITH\s+(?:RECURSIVE\s+)?|,\s*|^\s*)[`\"]?([A-Za-z_]\w*)[`\"]?\s*(?:\([^()]*\)\s*)?AS\s+(?:NOT\s+)?(?:MATERIALIZED\s+)?\(", re.I)
FRAGMENT_START = re.compile(r"^\s*(?:,\s*)?[`\"]?[A-Za-z_]\w*[`\"]?\s*(?:\([^()]*\)\s*)?AS\s+(?:NOT\s+)?(?:MATERIALIZED\s+)?\(", re.I)


def _no_comments(sql: str) -> str:
    return re.sub(r"/\*.*?\*/|--[^\n]*", " ", sql or "", flags=re.S)


def cte_names(sql: str) -> set[str]:
    return {m.lower() for t in (sql or "", _no_comments(sql)) for m in CTE_NAME.findall(t)}


def fragment_ctes(inventory: dict) -> dict[str, set[str]]:
    """directory -> the CTE names its statement fragments define (pieces of one statement the code joins: a part that
    starts at `, name AS (` or `name AS (`); a piece reads names another piece defines. The pieces' directory and its
    parent (code that joins the pieces of a queries/ folder) both read them."""
    out: dict[str, set[str]] = {}
    for s in (inventory or {}).get("call_sites") or []:
        if FRAGMENT_START.match(_no_comments(s.get("sql") or "")):
            d = Path(s.get("file") or "").parent
            for k in {str(d), str(d.parent)}:
                out.setdefault(k, set()).update(cte_names(s.get("sql") or ""))
    return out
SYSTEM_READ = re.compile(r"\b(?:system\.\w+|information_schema\.\w+|pg_catalog\.\w+|pg_\w+|sqlite_(?:temp_)?(?:master|schema))\b", re.I)


def system_table(name: str, engine: str) -> bool:
    """A table of the server's own catalog: it exists in every sandbox, no definition is built for it."""
    n = re.sub(r"[`\"\[\]]", "", name or "").lower()
    if engine == "sqlite":
        from .definitions import sqlite_catalog
        return sqlite_catalog(n)
    return n.startswith(("system.", "information_schema.", "pg_catalog.")) or n.split(".")[-1].startswith("pg_") \
        or (engine == "clickhouse" and n in ("numbers", "one", "zeros"))


def _rank_site(s: dict) -> tuple:
    """Which of the sites sending one statement stands for it: app code on a request path first."""
    return (_role(s) in ("app", "job"), bool(s.get("origins")), -len(str(s.get("file") or "")))


# ---------------------------------------------------------------------------- the statement's text and parameters

EPOCH_FN = re.compile(r"unixtimestamp|fromunix|to_timestamp", re.I)
TIME_TYPE = re.compile(r"time|date", re.I)
NUM_TYPE = re.compile(r"^(?:u?int\d*|integer|bigint|smallint|serial\w*|numeric|decimal\w*|real|double|float\w*|bigserial|smallserial)",
                      re.I)


def _numeric_operands(sql: str) -> str:
    """Bind plain ORM values in numeric SQL expression positions, never identifiers or opaque predicates.

    SQLite coerces arithmetic to numbers but compares a range over an expression with no column affinity.
    Supply numeric parameters on both sides. Keep the original SQL spelling (including date format strings).
    """
    import sqlglot
    from sqlglot import exp

    if "cc_numeric_" in sql:
        return sql
    marks = list(re.finditer(r"«(-?)([A-Za-z_]\w*)»", sql))
    if not marks:
        return sql
    masked = sql
    for m in reversed(marks):
        masked = masked[:m.start()] + f":cc_numeric_{m.start()}" + masked[m.end():]
    try:
        tree = sqlglot.parse_one(masked, read="sqlite")
    except (sqlglot.errors.SqlglotError, IndexError, TypeError, RecursionError, ValueError):
        return sql
    arithmetic = (exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Mod)
    numeric = set()
    for arg in tree.find_all(exp.Placeholder):
        parent = arg.parent
        if isinstance(parent, arithmetic) or (isinstance(parent, exp.Between) and arg.arg_key in ("low", "high")
                                              and isinstance(parent.this.unnest(), arithmetic)):
            numeric.add(arg.name)
    for m in reversed(marks):
        name = f"cc_numeric_{m.start()}"
        if name in numeric:
            sql = sql[:m.start()] + m[1] + "{" + name + ":integer}" + sql[m.end():]
    return sql


def text_of(site: dict, engine: str, cfg: dict) -> tuple[str | None, list[str], str]:
    """The statement as the sandbox runs it, with placeholders as the code writes them (`$n`, `?`, `{name:Type}`):
    (sql, notes, why_not). A statement read from a SQL file is fixed text like a literal."""
    from .loopbench import member_text
    s = dict(site)
    if s.get("resolution") in ("file", "unresolved", None, "") and (s.get("sql") or "").strip():
        s["resolution"] = "literal"
    sql, notes, why = member_text(s, engine, int(cfg["limit_value"]), lists=True)
    if sql is None and engine == "sqlite" and s.get("resolution") == "orm" and "«" in (s.get("sql") or ""):
        numeric = _numeric_operands(s["sql"])
        if numeric != s["sql"]:
            sql, notes, why = member_text({**s, "sql": numeric}, engine, int(cfg["limit_value"]), lists=True)
            notes.append("integer stand-ins for arithmetic operands in the ORM expression")
    if sql is None:
        return None, notes, why
    if re.search(r"\{\{|\{%|\$\{", sql):
        return None, notes, "template text in the statement (a part only known when it is rendered)"
    return sql.strip().rstrip(";").strip(), notes, ""


def column_types(definition: dict, engine: str, facts=None) -> dict[str, str]:
    """column (lower case) -> its type as the engine spells it, from the definition (the real catalog's columns first)."""
    out: dict[str, str] = {}
    if facts is not None and definition.get("source") == "real catalog":
        t = facts.tables(engine).get(definition["name"].split(".")[-1] if engine == "clickhouse" else definition["name"]) or {}
        for c in t.get("columns") or []:
            out[c["name"].lower()] = c.get("type") or ""
    if out:
        return out
    from .rank import _columns
    got = _columns(definition.get("create_sql") or "", definition.get("name") or "")
    for col, text in (got[1] if got else {}).items():
        rest = text.split(" ", 1)[1] if " " in text else ""
        out[col.strip('`"').lower()] = _type_words(rest, engine)
    return out


STOP_WORDS = re.compile(r"\s+(?:NOT\s+NULL|NULL|DEFAULT|PRIMARY|REFERENCES|UNIQUE|CHECK|COLLATE|GENERATED|CONSTRAINT|MATERIALIZED|ALIAS|"
                        r"EPHEMERAL|CODEC|COMMENT|TTL|AS)\b.*$", re.I)


def _type_words(rest: str, engine: str) -> str:
    """The type at the start of a column's text (`timestamp with time zone NOT NULL` -> `timestamp with time zone`)."""
    if engine == "clickhouse":
        depth, end = 0, len(rest)
        for i, ch in enumerate(rest):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            elif ch == " " and depth == 0:
                end = i
                break
        return rest[:end].strip()
    return STOP_WORDS.sub("", " " + rest).strip()


def _ch_param_type(t: str) -> str:
    """A ClickHouse parameter's type for a column of type `t`: LowCardinality left out (a parameter is a plain value)."""
    t = t.strip()
    m = re.fullmatch(r"LowCardinality\((.*)\)", t)
    if m:
        return _ch_param_type(m.group(1))
    m = re.fullmatch(r"Nullable\((.*)\)", t)
    if m:
        return f"Nullable({_ch_param_type(m.group(1))})"
    return t


def _pg_param_type(t: str) -> str:
    from .observed import pg_one_word
    t = re.sub(r"\(.*?\)", "", t or "").strip().lower()
    t = {"serial": "integer", "serial4": "integer", "bigserial": "bigint", "serial8": "bigint", "smallserial": "smallint"}.get(t, t)
    return pg_one_word(t) if t else "text"


def _scalar(t: str) -> str:
    """The element type of an array type, the type itself otherwise."""
    m = re.fullmatch(r"Array\((.*)\)", t.strip())
    if m:
        return m.group(1)
    return t[:-2] if t.endswith("[]") else t


def _value(engine: str, typ: str, column: str, op: str, cfg: dict, n: int):
    """A value of `typ` for a placeholder: an equality's is one the fixture puts on rows; a range spans every generated row."""
    base = re.sub(r"^(?:Nullable|LowCardinality)\((.*)\)$", r"\1", typ.strip())
    low = base.lower()
    if op in (">", ">=", "lower"):
        if TIME_TYPE.search(low):
            return cfg["time_low"][:10] if low == "date" or low.startswith("date") and "time" not in low else cfg["time_low"]
        return -1_000_000_000 if not low.startswith("uint") else 0
    if op in ("<", "<=", "upper"):
        if TIME_TYPE.search(low):
            return cfg["time_high"][:10] if low == "date" or low.startswith("date") and "time" not in low else cfg["time_high"]
        return 2_000_000_000
    if op in ("like", "ilike"):
        return "%"
    if op in ("not like", "not ilike", "!=", "<>"):
        return "codecop-none" if not NUM_TYPE.match(low) and low not in ("uuid",) else (
            "ffffffff-ffff-4fff-8fff-ffffffffffff" if low == "uuid" else -1)
    if low == "uuid":
        return f"00000000-0000-4000-8000-{n:012d}"
    if NUM_TYPE.match(low):
        return n
    if low.startswith("bool"):
        return "true" if engine != "clickhouse" else 1
    if TIME_TYPE.search(low):
        return cfg["time_low"] if "time" in low else cfg["time_low"][:10]
    if low.startswith("json"):
        return "{}"
    if low.startswith(("map", "tuple", "array")) or low.endswith("[]"):
        return None
    return f"{column}_{n}"


def _pg_array_item(v) -> str:
    """One item of a PostgreSQL array literal: quoted when it holds a character the literal gives a meaning to."""
    t = str(v)
    return '"' + t.replace("\\", "\\\\").replace('"', '\\"') + '"' if re.search(r'[{},"\\\s]', t) or t == "" or t.upper() == "NULL" else t


def typed_sql(sql: str, tables: list[str], types_by_table: dict[str, dict[str, str]], engine: str, cfg: dict,
              known=None) -> tuple[str | None, dict, str]:
    """The statement with every placeholder written `{pN:type}` and what each stands for:
    (sql, {pN: {type, column, table, op, value}}, why_not). The typing is typedparams.bind's (one typing path for the
    schema check, the plan gate and the pass): the column a value is compared with, a cast, a function the value goes
    through (`toUUID(?)`, `fromUnixTimestamp64Milli(?)`), LIMIT / OFFSET, an INSERT's column; more spellings (`:name`,
    `%(name)s`, `@name`). The values are the pass's: an equality's is one the fixture puts on rows, a range spans every
    generated row. A placeholder nothing types is a stand-in of text; the plan gate tells whether the statement plans
    with it (`stand_in_type` when not) and tries other types. `known(table, column)`: the values the repository names for
    a text column (knownvalues.for_parameter): an equality or IN list on it takes those, never a made-up `column_1`."""
    from . import typedparams as TP
    cols = {t: dict(types_by_table.get(t) or {}) for t in tables}
    b = TP.bind(sql, engine, cols)
    positions = baseline_lists.bind_positions(b, PARAM_TOKEN)
    params: dict[str, dict] = {}
    final_type: dict[str, str] = {}
    for name, raw in b.params.items():
        typ = b.types.get(name) or ""
        op = b.ops.get(name) or "value"
        table, column = b.columns.get(name) or ("", "")
        through = b.through.get(name, "")
        listed = typ.startswith("Array(") or typ.endswith("[]")
        scalar_t = _scalar(typ)
        if engine in ("postgres", "sqlite"):
            ptype = _pg_param_type(scalar_t) + ("[]" if listed else "")
        else:
            ptype = typ if b.basis.get(name) == "declared" else _ch_param_type(typ)
        rng = op in (">", ">=", "<", "<=", "lower", "upper")
        tok = re.search(r"\{" + re.escape(name) + r"\s*:", b.sql)
        left = b.sql[:tok.start()] if tok else ""
        numeric = bool(NUM_TYPE.match(re.sub(r"^(?:Nullable|LowCardinality)\((.*)\)$", r"\1", scalar_t.strip())))
        named: list = []
        if op == "limit":
            value = int(cfg["limit_value"])
        elif op == "offset":
            value = int(cfg["offset_value"])
        elif op == "interval" or scalar_t.lower().startswith("interval"):
            value = "3650 days" if scalar_t.lower().startswith("interval") else 3650
        elif not numeric and (TZ_LEFT.search(left) or re.search(r"time_?zone|(?:^|_)tz$", name, re.I)):
            value = "UTC"           # a time zone argument: toTimeZone(t, {tz:String}), toStartOfDay(t, {tz:String})
        elif not numeric and UNIT_LEFT.search(left):
            value = "day"           # an interval's unit: toInterval(1, {unit:String}), date_trunc({unit}, ...), INTERVAL 1 {unit}
        elif numeric and through and (EPOCH_FN.search(through) or TIME_TYPE.search(through)):
            # a number the code turns into a time (fromUnixTimestamp({start:Int64})): the type wins, never a time's text
            scale = 1000 if "milli" in through else 1_000_000 if "micro" in through else 1_000_000_000 if "nano" in through else 1
            value = (0 if op in (">", ">=", "lower") else 4_102_444_800 * scale) if rng else 1_767_225_600 * scale
        elif through and EPOCH_FN.search(through) and rng:
            scale = 1000 if "milli" in through else 1_000_000 if "micro" in through else 1_000_000_000 if "nano" in through else 1
            value = 0 if op in (">", ">=", "lower") else 4_102_444_800 * scale      # every generated time is inside [1970, 2100)
        elif through.startswith("touuid"):
            value = "00000000-0000-4000-8000-000000000001"
        elif (b.basis.get(name) == "time_text" or (through and TIME_TYPE.search(through))) and (rng or not column):
            value = _value(engine, "DateTime", column or name, op if rng else ">=", cfg, 1)
        elif table or b.basis.get(name) in ("cast", "declared"):
            col_t = (types_by_table.get(table) or {}).get(column) or ""
            if re.search(r"\buuid\b", col_t, re.I) and not re.search(r"\buuid\b", scalar_t, re.I):
                scalar_t = "UUID"           # toString(uuid_col) = ?: text that is one of the column's values
            position = positions.get(name, 1) if op == "in" else 1
            value = _value(engine, scalar_t, column or name,
                           op if op not in ("in", "not in", "set", "value") else ("!=" if op == "not in" else "="), cfg, position)
            named = known(table, column) if known and column and op in ("=", "==", "in") and isinstance(value, str) \
                and value == f"{column}_{position}" else []
            if named:
                value = named[(position - 1) % len(named)]
        else:
            value = raw             # typedparams' neutral value of the type
            if isinstance(value, bool):
                value = 1 if engine == "clickhouse" else "true"
            elif isinstance(value, list):
                value = value[0] if value else None
            elif listed and isinstance(value, str) and value.startswith("{") and value.endswith("}"):
                value = value[1:-1].split(",")[0].strip('"') or None     # PostgreSQL's array text: its first item
        if value is None:
            if op == "stand_in" or not table:
                # "qopt": a neutral text value, kept from before the rename (formerly qopt) so the data stays the same
                value = "qopt"
            else:
                return None, {}, f"parameter_not_typed: no value of type {ptype} for parameter {name}"
        values = [value]
        if listed:
            # a list of `in_list_size` values (the first is the one the fixture puts on rows; the others get rows of their
            # own), as the code sends a list; a NOT IN list keeps its one value no row holds
            if op == "in" and table and column:
                more = [_value(engine, scalar_t, column, "=", cfg, i) for i in range(2, max(1, int(cfg["in_list_size"])) + 1)]
                if named:       # the repository's own values first, then made-up ones up to the list's size
                    more = named[1:] + more[: max(int(cfg["in_list_size"]) - len(named), 0)]
                values += [v for v in more if v is not None and v != value]
            if engine == "clickhouse":
                value = "[" + ", ".join((repr(v) if isinstance(v, str) else str(v)).replace('"', "'") for v in values) + "]"
            else:
                value = "{" + ",".join(_pg_array_item(v) for v in values) + "}"
        final_type[name] = ptype
        params[name] = {"type": ptype, "column": column, "table": table, "op": op, "value": value,
                        **({"values": values} if listed else {})}
    text = PARAM_TOKEN.sub(lambda m: "{" + f"{m.group(1)}:{final_type[m.group(1)]}" + "}" if m.group(1) in final_type else m.group(0), b.sql)
    if engine == "sqlite":
        return _typed_sql_sqlite(text, params, cfg)
    if engine == "postgres":
        # `INTERVAL $1`: a parameter is no interval literal (`INTERVAL CAST(...)` is a syntax error); written as a cast
        def interval(m: re.Match) -> str:
            n = m.group(1)
            if n in params:
                params[n].update(type="interval", value="3650 days" if params[n]["op"] != "interval" else "3650 days")
            return "CAST({" + n + ":interval} AS interval)"
        text = re.sub(r"\bINTERVAL\s+\{(\w+)\s*:[^{}]+\}", interval, text, flags=re.I)
    return text, params, ""


PARAM_TOKEN = re.compile(r"\{(\w+)\s*:\s*[^{}]+\}")
TZ_LEFT = re.compile(r"\b(?:toTimeZone|toDateTime64|toDateTime|toDate32|toDate|toStartOf\w+|toUnixTimestamp|toYYYYMMDD|toYYYYMM|toHour|"
                     r"toMonday|toDayOfWeek|toRelative\w+|now64|now|today|parseDateTime\w*)\s*\((?:[^()]|\([^()]*\))*,\s*$", re.I)
UNIT_LEFT = re.compile(r"(?:\btoInterval\s*\(\s*[^,()]+,|\bINTERVAL\s+[^\s,()]+|\b(?:date_?trunc|dateTrunc|date_?diff|dateDiff|date_?add|dateAdd|"
                       r"date_?sub|dateSub|timestamp_?add|timestamp_?sub|age)\s*\()\s*$", re.I)


def _typed_sql_sqlite(text: str, params: dict, cfg: dict) -> tuple[str, dict, str]:
    """Keep SQLite scalar binds intact, including IN (:name), which PostgreSQL rewrites to ANY."""
    if params and "json_" in text.lower():
        from .sqlite_json import iterator_parameters
        for name in iterator_parameters(PARAM_TOKEN.sub(r":\1", text)):
            if name in params and params[name]["op"] == "stand_in":
                size = max(1, int(cfg["in_list_size"]))
                params[name].update(type="TEXT", value=json.dumps(list(range(1, size + 1))))
    for v in params.values():
        v["type"] = "INTEGER" if NUM_TYPE.match(_scalar(v["type"])) else "TEXT"
        if isinstance(v["value"], str) and v["value"] == "true":
            v["value"] = 1
    return PARAM_TOKEN.sub(lambda m: "{" + f"{m.group(1)}:{params[m.group(1)]['type']}" + "}" if m.group(1) in params else m.group(0),
                           text), params, ""


# ---------------------------------------------------------------------------- ORM expressions left in a translation

ORM_COL = r"col\(\s*(\w+)\.(\w+)\s*\)|(\w+)\.(\w+)"
ORM_FORMS = [
    # (pattern over the «…» text, SQL it becomes; {a}/{b} are columns, {v} a parameter)
    (re.compile(r"^(?:" + ORM_COL + r")\s*(==|!=|>=|<=|>|<)\s*(?:" + ORM_COL + r")$"), "cmp_cols"),
    (re.compile(r"^(?:" + ORM_COL + r")\s*(==|!=|>=|<=|>|<)\s*[\w.()\[\]'\"]+$"), "cmp_value"),
    (re.compile(r"^(?:" + ORM_COL + r")\.(in_|not_in)\(.*\)$"), "in"),
    (re.compile(r"^(?:" + ORM_COL + r")\.(desc|asc)\(\)$"), "order"),
    (re.compile(r"^(?:" + ORM_COL + r")\.(is_|is_not|isnot)\(\s*None\s*\)$"), "null"),
    (re.compile(r"^(?:" + ORM_COL + r")\.(startswith|endswith|contains|like|ilike)\(.*\)$"), "like"),
    (re.compile(r"^col\(\s*(\w+)\.(\w+)\s*\)$"), "column"),
]


def _snake(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def orm_parts(site: dict, tables: list[str], types: dict[str, dict[str, str]]) -> dict:
    """The site with the ORM expressions its translation left as «…» written as SQL where the form is plain: a column
    compared with a column or a value (`col(Trace.flow_id) == col(Flow.id)`, `col(Job.id) == job_id`), `.in_()`, `.desc()`,
    `.is_(None)`, `.startswith()`, and an optional filter (`optional: user.username = username`, run with the filter in).
    A value becomes a parameter; a model's attribute becomes the column of the statement's table that has it. Any other
    «…» is left for member_text, which says it is a run-time part. Copies; the site is not changed."""
    sql = site.get("sql") or ""
    if "«" not in sql or site.get("resolution") not in ("orm", "template"):
        return site
    n = [9000]

    def column(model: str, field: str) -> str | None:
        f = field.lower()
        owners = [t for t in tables if f in (types.get(t) or {})]
        if not owners:
            return None
        guess = _snake(model)
        guess_b = re.sub(r"_(table|model|record)$", "", guess)
        pick = next((t for t in owners if t in (guess, guess_b, guess + "s", guess_b + "s")), owners[0] if len(owners) == 1 else None)
        if pick is None:
            pick = next((t for t in owners if guess_b.startswith(t) or t.startswith(guess_b)), owners[0])
        return f"{pick}.{field}"

    def value() -> str:
        n[0] += 1
        return f"${n[0]}"

    def one(inner: str) -> str | None:
        text = inner.strip()
        if text.startswith("optional:"):
            text = text[len("optional:"):].strip()
            if "…" in text:
                return None
            # SQL with the code's values as parameters: `a.b = name`, `a.b >= parse(d['k'])`, `LIKE LOWER(f'%(q)%')` -> `$n`
            sub = optionals.code_values(text, tables, value)
            return None if "«" in sub or "col(" in sub or not optionals.is_sql(sub) else sub
        if text.startswith("~"):
            inner_sql = one(text[1:])         # `~col(M.name).startswith(p)`: the condition negated
            return f"NOT ({inner_sql})" if inner_sql else None
        if (lab := re.fullmatch(r"(.+)\.label\(\s*['\"](\w+)['\"]\s*\)", text)):
            inner_sql = one(lab.group(1))     # `col(Flow.name).label('flow_name')`
            return f"{inner_sql} AS {lab.group(2)}" if inner_sql else None
        if (cte := re.fullmatch(r"(\w+)\.c\.(\w+)", text)):
            return f"{cte.group(1)}.{cte.group(2)}"   # a subquery's or CTE's column (`cte.c.position`)
        for pat, form in ORM_FORMS:
            m = pat.fullmatch(text)
            if not m:
                continue
            g = m.groups()
            left = column(g[0] or g[2], g[1] or g[3]) if form != "column" else column(g[0], g[1])
            if left is None:
                return None
            if form == "cmp_cols":
                right = column(g[5] or g[7], g[6] or g[8])
                return None if right is None else f"{left} {'=' if g[4] == '==' else g[4]} {right}"
            if form == "cmp_value":
                return f"{left} {'=' if g[4] == '==' else g[4]} {value()}"
            if form == "in":
                return f"{left} {'NOT IN' if g[4] == 'not_in' else 'IN'} ({value()})"
            if form == "order":
                return f"{left} {g[4].upper()}"
            if form == "null":
                return f"{left} IS {'NULL' if g[4] == 'is_' else 'NOT NULL'}"
            if form == "like":
                lit = re.search(r"\(\s*'([^'%\\]*)'\s*\)$", text)
                if lit and g[4] in ("startswith", "endswith", "contains"):
                    pat = {"startswith": "{}%", "endswith": "%{}", "contains": "%{}%"}[g[4]].format(lit.group(1))
                    return f"{left} LIKE '{pat}'"       # the code's own text: the filter keeps its meaning
                return f"{left} {'ILIKE' if g[4] == 'ilike' else 'LIKE'} {value()}"
            return left
        return None
    out, last, changed = [], 0, False
    marks = list(re.finditer(r"«([^«»]*)»", sql))
    opt = [(m.group(1).strip()[len("optional:"):].strip(), one(m.group(1))) for m in marks if m.group(1).strip().startswith("optional:")]
    kept, left = optionals.choose(opt)
    n[0] = 9000                 # parameters numbered in the order they appear in the statement
    k = -1
    for m in marks:
        if m.group(1).strip().startswith("optional:"):
            k += 1
            # one of the statement's real forms: measured without a filter that is left out
            got = one(m.group(1)) if k in kept else optionals.LEFT_OUT
            if k in kept:
                opt[k] = (opt[k][0], got)
        else:
            got = one(m.group(1))
        if got is None:
            continue
        out.append(sql[last:m.start()] + got)
        last = m.end()
        changed = True
    if not changed:
        return site
    out.append(sql[last:])
    done = {**site, "sql": optionals.drop_left_out("".join(out))}
    if opt:
        done["optional_filters"] = {"measured": [opt[i][1] for i in sorted(kept)], "left_out": left}
    return done


PG_RESERVED = {"user", "order", "group", "end", "table", "column", "check", "default", "limit", "offset", "window", "analyse",
               "analyze", "select", "where", "from", "to", "with", "when", "grant", "all", "desc", "asc", "case", "do", "only",
               "references", "primary", "foreign", "unique", "constraint", "current_user", "session_user", "user_role"}


def _quote_orm_fields(sql: str, tables: list[str], columns: dict) -> str:
    """ORMs quote conflicting identifiers. Quote only known qualified fields in the translated SQL."""
    import sqlglot
    from sqlglot.tokens import TokenType

    keywords = PG_RESERVED | {"index", "values", "join", "transaction", "set", "add", "delete", "update", "insert",
                              "on", "as", "distinct", "in", "between", "not", "or", "and", "null", "cast", "is", "into",
                              "returning", "having", "union", "create", "drop", "alter", "exists", "then", "else"}
    wanted = {t: keywords.intersection(columns.get(t, {})) for t in tables}
    if not any(wanted.values()):
        return sql
    try:
        tokens = sqlglot.tokenize(sql, read="sqlite")
    except sqlglot.errors.TokenError:
        return sql
    for owner, dot, field in reversed(list(zip(tokens, tokens[1:], tokens[2:]))):
        if (dot.token_type == TokenType.DOT and field.text.lower() in wanted.get(owner.text.lower(), ())
                and sql[field.start:field.end + 1] == field.text):
            sql = sql[:field.start] + '"' + field.text + '"' + sql[field.end + 1:]
    return sql


def quote_reserved(sql: str, tables: list[str]) -> str:
    """PostgreSQL: a table whose name is a reserved word (`user`, `order`, `group`) written bare, as an ORM translation
    leaves it (`FROM user WHERE user.id = $1`), quoted the way the ORM sends it (`FROM "user" WHERE "user".id = $1`)."""
    for t in tables:
        if t.lower() not in PG_RESERVED - {"user_role"}:
            continue
        sql = re.sub(rf"(?<![\w\".]){re.escape(t)}(?=\.\w)", f'"{t}"', sql)
        sql = re.sub(rf"\b(FROM|JOIN|UPDATE|INTO)\s+{re.escape(t)}\b(?!\.)", rf'\1 "{t}"', sql, flags=re.I)
    return sql


# ---------------------------------------------------------------------------- a table named at run time

TABLE_SLOT = re.compile(r"\b(FROM|JOIN)\s+«([^«»]*)»", re.I)
_WORD = re.compile(r"(?<![\w.'\"`])([A-Za-z_]\w*)\b(?!\s*\()")


def infer_tables(site: dict, columns: dict[str, dict[str, str]], min_columns: int = 3) -> tuple[dict, list[str]]:
    """(the site with each `FROM «expr»` / `JOIN «expr»` written as the one table whose columns the statement names, the
    notes). A table name the code computes (`FROM «s.table()»`, `FROM «tableName»`) is taken as the table of the engine
    that holds the most of the statement's column names, at least `min_columns` of them, strictly more than any other;
    else the slot stays (the statement is still not runnable). Only a statement with one such slot is changed."""
    sql = site.get("sql") or ""
    slots = TABLE_SLOT.findall(sql)
    if len(slots) != 1 or not columns:
        return site, []
    from .engines.base import QUOTED
    bare = QUOTED.sub(" ", PH_ANY.sub(" ", sql))
    words = {w.lower() for w in _WORD.findall(bare)}
    scored = sorted(((len(words & set(cols)), t) for t, cols in columns.items()), reverse=True)
    if not scored or scored[0][0] < min_columns or (len(scored) > 1 and scored[1][0] == scored[0][0]):
        return site, []
    hit, table = scored[0]
    expr = slots[0][1]
    new_sql = sql.replace(f"«{expr}»", table, 1)
    tables = [table if t == f"«{expr}»" or "«" in t else t for t in site.get("tables") or []] or [table]
    note = (f"the table `{expr}` names at run time is taken as {table}: the table holding {hit} of the column names the "
            "statement reads (no other holds as many)")
    return {**site, "sql": new_sql, "tables": list(dict.fromkeys(tables))}, [note]


PH_ANY = re.compile(r"«[^«»]*»")


# ---------------------------------------------------------------------------- the bench input

def definition_of(name: str, engine: str, inventory: dict, facts, loaded: dict, readers: list[str],
                  usage: dict | None = None) -> dict | None:
    """The definition a table of the statement is built from: one the run already loads, the real catalog's, the repository's,
    else (`usage`: the pass's settings) one assembled from the statements that use it (usageschema)."""
    from . import loopschema
    key = _bare(name)
    if key in loaded:
        return loaded[key]
    d = None
    if facts is not None:
        bare = re.sub(r'[`"]', "", name)
        d = facts.definition(engine, bare) or (facts.definition(engine, key) if engine != "clickhouse" else None)
        if d is None and engine == "postgres" and "." in bare and bare.split(".")[0] == "public":
            d = facts.definition(engine, bare.split(".", 1)[1])
    if d is None:
        d = loopschema.definition(inventory, re.sub(r'[`"]', "", name), engine, readers)
        # a sibling repository's real definition (siblings.py adds those tables to the inventory, only for names this
        # repository does not define); rule-based inference of a table nobody defines takes the slot after this one
        sib = next((t.get("from_repo") for t in (inventory or {}).get("tables") or []
                    if t.get("from_repo") and _bare(str(t.get("name") or "")) == key), None)
        if d is not None and sib:
            # used only when it fits the statements as well as this repository's own definition or the inferred one
            from . import deffit, usageschema
            own_inv = {**inventory, "tables": [t for t in inventory.get("tables") or [] if not t.get("from_repo")]}
            own = loopschema.definition(own_inv, re.sub(r'[`"]', "", name), engine, readers)
            inferred = deffit.with_conflict_keys(usageschema.definition(inventory, re.sub(r'[`"]', "", name), engine, usage),
                                                 inventory, engine, name) if usage is not None else None
            d = deffit.choose({**d, "source": "sibling", "from_repo": sib}, sib, [("own", own), ("inferred", inferred)],
                              inventory, engine, name)
    if usage is not None:
        from . import usageschema       # a table the repository only reads: assembled from its statements, labelled so;
        # one it defines in part (a fixture, a doc): completed with the columns its statements read
        d = usageschema.complete(d, inventory, engine, usage) if d is not None else \
            usageschema.definition(inventory, re.sub(r'[`"]', "", name), engine, usage)
    return copy.deepcopy(d) if d else None


def extend(rank: dict | None, profile: dict | None, inventory: dict, engine: str, facts=None, settings: dict | None = None,
           gate: dict | None = None, families: dict | None = None) -> tuple[dict | None, dict | None, dict]:
    """rank and profile with a candidate for every SELECT of `engine` the run does not already measure (copies; the files
    on disk are not changed), and the pass's document: {statements, skipped, gate, by_reason}. `gate`: finding -> the plan
    gate's earlier result (plangate.py); a statement that did not plan is left out of the candidates and keeps its reason."""
    from . import catalog_profile, knownvalues, loopschema
    cfg = settings_of(settings)
    doc = {"schema_version": SCHEMA_VERSION, "engine": engine, "settings": cfg, "statements": [], "skipped": {},
           "by_reason": {}, "tables": {"catalog": 0, "repository": 0, "sibling": 0, "agent": 0}}
    if cfg["enabled"] and engine == "mongodb":
        from . import baseline_mongo        # a command as JSON, not SQL text: the same pass on the command
        return baseline_mongo.extend(rank, profile, inventory, cfg)
    if not cfg["enabled"] or engine not in ("postgres", "clickhouse", "sqlite"):
        return rank, profile, doc
    groups, skipped = statements(inventory, engine, cfg, families)
    rank = copy.deepcopy(rank) if rank else {"engine": engine, "engine_version": "", "candidates": [], "table_definitions": [],
                                              "agent": {"runner": "", "model": "", "cost_usd": 0.0}, "shortlist": [], "rejected": []}
    profile = copy.deepcopy(profile) if profile else {"engine": engine, "tables": []}
    covered_ids = {str(c.get("id")) for c in rank.get("candidates") or [] if c.get("baseline_sql") and c.get("sql_from") != "query_log"}
    by_id = {str(s.get("id")): s for s in inventory.get("call_sites") or []}
    covered_hash = {by_id[i].get("sql_hash") for i in covered_ids if i in by_id}
    loaded = {_bare(d["name"]): d for d in rank.get("table_definitions") or []}
    agent_tables = {_bare(t["name"]) for t in profile.get("tables") or [] if t.get("basis") not in ("catalog, no agent", "schema only, no agent")}
    readers: dict[str, list[str]] = {}
    for g in groups:
        for t in g["site"].get("tables") or []:
            readers.setdefault(_bare(t), []).append(g["site"].get("file") or "")
    table_names = {_bare(str(t.get("name") or "")) for t in inventory.get("tables") or []}
    from .sqlite_views import ViewGraph
    view_graph = ViewGraph(inventory.get("views") or [], loaded, table_names) if engine == "sqlite" else None
    views = set(view_graph.views) if view_graph else {_bare(v["name"]) for v in inventory.get("views") or []} - table_names
    added: dict[str, dict] = {}
    types_cache: dict[str, dict[str, str]] = {}
    out: list[dict] = []
    gate = gate or {}
    all_columns = None              # every table's columns of the engine, read once a statement needs a table inferred
    frag_ctes = fragment_ctes(inventory)
    groups.sort(key=lambda g: (-len(g["site_ids"]), g["sql_hash"]))
    for g in groups:
        site, h = g["site"], g["sql_hash"]
        entry = {"finding": label(h), "sql_hash": h, "site_ids": g["site_ids"], "site": {"file": site.get("file"), "line": site.get("line")},
                 **({"family_variant": site["family_variant"]} if site.get("family_variant") else {})}
        if h in covered_hash or any(i in covered_ids for i in g["site_ids"]):
            entry["state"], entry["reason"] = "covered", "covered_by_agent"
            doc["statements"].append(entry)
            continue
        if cfg["max_statements"] and len(out) >= cfg["max_statements"]:
            entry["state"], entry["reason"] = "not_measured", "over_max_statements"
            doc["statements"].append(entry)
            continue
        inferred_notes: list[str] = []
        if TABLE_SLOT.search(site.get("sql") or ""):
            if all_columns is None:
                from . import sandboxschema
                all_columns = sandboxschema.columns_of(engine, getattr(facts, "catalog", None), inventory)
            site, inferred_notes = infer_tables(site, all_columns)
        raw_tables = [t for t in site.get("tables") or [] if t and not t.startswith("?")]
        # a ClickHouse query parameter that names a table (`FROM {source:Identifier}`) is a run-time name too
        param_tables = {m.lower() for m in IDENT_PARAM.findall(site.get("sql") or "")}
        if any("«" in t or "»" in t or _bare(t) in param_tables for t in raw_tables):
            entry.update(state="not_measured", reason="run_time_parts_in_text", detail="a table name is only known at run time")
            doc["statements"].append(entry)
            continue
        ctes = cte_names(site.get("sql") or "") | (frag_ctes.get(str(Path(site.get("file") or "").parent), set()) - table_names)
        raw_tables = [t for t in raw_tables if _bare(t) not in ctes and not system_table(t, engine)]
        tables = list(dict.fromkeys(_bare(t) for t in raw_tables))
        if not tables and SYSTEM_READ.search(site.get("sql") or ""):
            tables = []         # reads only the server's own catalog: runs in the sandbox as it is
        elif not tables:
            dynamic = "«" in (site.get("sql") or "")
            entry.update(state="not_measured", reason="run_time_parts_in_text" if dynamic else "no_table_definition",
                         detail="the statement has unresolved run-time parts" if dynamic else "no base table identified")
            doc["statements"].append(entry)
            continue
        on_view = [t for t in tables if t in views]
        view_order = []
        if on_view:
            resolved = view_graph.resolve(on_view) if view_graph else None
            if not resolved:
                entry.update(state="not_measured", reason="reads_a_view", tables=on_view,
                             detail=f"cannot resolve current view definitions for {', '.join(on_view[:4])}")
                doc["statements"].append(entry)
                continue
            physical, view_order = resolved
            raw_tables = [t for t in raw_tables if _bare(t) not in views] + physical
            tables = list(dict.fromkeys(_bare(t) for t in raw_tables))
            entry["views"] = view_order
            inferred_notes.append("SQLite views: " + ", ".join(f"{n} ({view_graph.views[n]['at']})" for n in view_order))
        defs: dict[str, dict] = {}
        lacking = []
        for raw in raw_tables:
            t = _bare(raw)
            if t in defs:
                continue
            d = loaded.get(t) or added.get(t) or definition_of(raw, engine, inventory, facts, loaded, readers.get(t) or [], cfg)
            if d is None:
                lacking.append(t)
            else:
                defs[t] = d
        if lacking:
            # no definition anywhere: the gate's typed reason, without starting the sandbox for it
            entry.update(state="does_not_plan", reason="table_not_pulled", tables=lacking,
                         detail=f"no definition of {', '.join(lacking[:4])} in the pulled catalog or the repository's schema")
            doc["statements"].append(entry)
            continue
        if any(d.get("from_repo") for d in defs.values()):
            entry["sibling_tables"] = [{"table": t, "repo": d["from_repo"]} for t, d in defs.items() if d.get("from_repo")]
        if any(d.get("from_usage") for d in defs.values()):
            # assembled from usage: still no definition anywhere, so it stays on the project's list of tables to find
            entry["inferred_tables"] = [t for t, d in defs.items() if d.get("from_usage")]
        for t, d in defs.items():
            if t not in types_cache:
                types_cache[t] = column_types(d, engine, facts)
        site, all_notes = optionals.all_value_form(site, inventory)
        runnable, list_notes = baseline_lists.joined_values(site, tables, types_cache)
        sql, notes, why = text_of(orm_parts(runnable, tables, types_cache), engine, cfg)
        notes = list(notes) + all_notes + list_notes
        if sql is not None and engine == "sqlite" and site.get("resolution") == "orm":
            sql = _quote_orm_fields(sql, tables, types_cache)
        if sql is not None and engine == "postgres":
            sql = quote_reserved(sql, tables)
        if sql is None:
            entry["state"] = "not_measured"
            entry["reason"] = "run_time_parts_in_text" if "run time" in why or "template" in why or "rendered" in why else "no_statement_text"
            entry["detail"] = why[:300]
            doc["statements"].append(entry)
            continue
        sql_t, params, why = typed_sql(sql, tables, types_cache, engine, cfg,
                                       known=lambda t, c: knownvalues.for_parameter(inventory, engine, t, c))
        if sql_t is None:
            entry.update(state="not_measured", reason="parameter_not_typed", detail=why[:300])
            doc["statements"].append(entry)
            continue
        listed = [k for k, v in params.items() if len(v.get("values") or []) > 1]
        if listed:
            notes.append(f"list parameter{'s' if len(listed) > 1 else ''} {', '.join(listed)} run with "
                         f"{max(len(params[k]['values']) for k in listed)} values each (setting [baseline] in_list_size)")
        if view_order:
            view_graph.attach(view_order, defs)
        f = label(h)
        prior = gate.get(f)
        if prior and prior.get("fingerprint") == _fingerprint(sql_t, defs) and not prior.get("ok"):
            entry.update(state="does_not_plan", reason=prior.get("reason") or "does_not_plan", error_class=prior.get("class"),
                         detail=prior.get("error", "")[:300])
            doc["statements"].append(entry)
            continue
        for t, d in defs.items():
            if t not in loaded and t not in added:
                added[t] = d
        cand = {"finding": f, "id": str(site.get("id")), "title": statement_title(sql_t, [defs[t]["name"] for t in tables if t in defs], site),
                "severity": "low", "confidence": "high", "baseline_sql": sql_t, "original_sql": site.get("sql") or "",
                "params": {k: v["value"] for k, v in params.items()},
                "param_ops": {k: ("stand_in" if v["op"] == "stand_in" or (not v["column"] and v["op"] not in ("limit", "offset", "interval"))
                                  else v["op"]) for k, v in params.items()},
                "tables": [defs[t]["name"] for t in tables if t in defs], "variants": [], "causes": [],
                "sql_from": "code", "baseline_pass": True, "same_sql_sites": len(g["site_ids"]),
                "gate_fingerprint": _fingerprint(sql_t, defs),
                "site": {"file": site.get("file"), "line": site.get("line")},
                "assumptions": list(notes) + inferred_notes + ["a baseline of the code's own statement, every parameter typed from what it is compared "
                                              "with; values put on a few rows so it returns rows (no agent)"],
                "baseline_params": params, "_column_types": {t: types_cache.get(t) or {} for t in tables}}
        if site.get("origins"):
            cand["origin"] = {"role": _role(site) or "app", "kind": (site["origins"][0] or {}).get("kind") or "",
                              "entry_points": [{k: o.get(k) for k in ("kind", "name", "file", "line")} for o in site["origins"][:3]]}
        out.append(cand)
        entry.update(state="candidate", tables=cand["tables"])
        doc["statements"].append(entry)
    for sid, why in skipped.items():
        doc["skipped"][sid] = why
    doc["by_reason"] = dict(Counter(e.get("reason") or e.get("state") for e in doc["statements"]
                                    if e.get("state") not in ("candidate",)) + Counter(skipped.values()))
    reconstructed = [c for c in rank.get("candidates") or [] if c.get("reconstruction")] if engine == "sqlite" else []
    if not out and not reconstructed:
        return rank, profile, doc
    # definitions, then the data: the catalog's description for pulled tables (catalog_profile), the columns alone otherwise
    rank["table_definitions"] = list(rank.get("table_definitions") or []) + [added[t] for t in sorted(added)]
    by_table = {_bare(t["name"]): t for t in profile.get("tables") or []}
    real = facts.tables(engine) if facts is not None else {}
    catalog_cands = [c for c in out if any(_bare(t) not in by_table and (real.get(t if engine != "clickhouse" else _bare(t))
                                                                           or real.get(_bare(t))) for t in c["tables"])]
    if catalog_cands and facts is not None:
        shadow = {"candidates": [dict(c) for c in catalog_cands]}
        r2, p2, _notes = catalog_profile.augment({**rank, "candidates": []}, profile, shadow, facts, engine)
        profile = p2
        by_table = {_bare(t["name"]): t for t in profile.get("tables") or []}
    lcfg = loopschema.settings_of(None)
    for t in sorted(added):
        if t not in by_table:
            prof_t = loopschema.schema_profile(added[t], inventory, engine, lcfg)
            profile.setdefault("tables", []).append(prof_t)
            by_table[t] = prof_t
            doc["tables"]["sibling" if added[t].get("from_repo") else "repository"] += 1
        elif t in agent_tables:
            doc["tables"]["agent"] += 1
        else:
            doc["tables"]["catalog"] += 1
    for d in rank.get("table_definitions") or []:
        t = _bare(d.get("name") or "")
        if t and t not in by_table and t not in added:
            # a table the agent's candidates read that no profile describes: the schema-only profile bench.load_tables would
            # write, but with the repository's own values for its state columns (it has no inventory there)
            prof_t = loopschema.schema_profile(d, inventory, engine, {**lcfg, "schema_rows": int(d.get("rows") or 0) or lcfg["schema_rows"]})
            if prof_t.get("columns"):
                profile.setdefault("tables", []).append(prof_t)
                by_table[t] = prof_t
    if engine == "sqlite":
        from .sqlite_fixtures import fit_windows
        for n, definition in loaded.items():
            if n not in types_cache and by_table.get(n, {}).get("basis") == "schema only, no agent":
                types_cache[n] = column_types(definition, engine, facts)
        doc["fixture_windows"] = fit_windows(by_table, rank.get("candidates") or [], types_cache)
    if reconstructed:
        # These statements may have had no SQL at discovery time, or arrived after a table was profiled.
        # Give them matching rows even in the schema-only path, without changing their actual bind values.
        from . import profile as profile_mod, sqlite_json
        profile_mod.rule_fixtures(profile, {**rank, "candidates": reconstructed})
        # A parameterized read can still have literal filters and compound joins. Use the
        # same pairing as direct SQL, with a small sample to avoid a large synthetic fanout.
        for c in reconstructed:
            names = [_bare(x) for x in c.get("tables") or []]
            if not names or not all(by_table.get(n, {}).get("basis") == "schema only, no agent" for n in names):
                continue
            _fixtures({**c, "_column_types": types_cache}, {n: by_table[n] for n in names},
                      {**lcfg, "fixture_share": 0, "fixture_min_rows": 4})
        queries = {"call_sites": [{"engine": "sqlite", "sql": PARAM_TOKEN.sub(r":\1", c["baseline_sql"]),
                                   "tables": c["tables"]} for c in reconstructed]}
        for name, table in by_table.items():
            if table.get("basis") != "schema only, no agent":
                continue
            docs = sqlite_json.columns(queries, name)
            for col in table.get("columns", []):
                field = col["name"].lower()
                if field in docs and col.get("kind") == "text":
                    col.pop("avg_len", None)
                    col.update(kind="categorical", values=sqlite_json.samples([], docs[field]),
                               source="schema only: JSON function in reconstructed SQL")
    for cand in out:
        _fixtures(cand, by_table, lcfg, sqlite=engine == "sqlite")
        cand.pop("baseline_params", None)
        cand.pop("_column_types", None)
    rank["candidates"] = list(rank.get("candidates") or []) + out
    return rank, profile, doc


def _fingerprint(sql: str, defs: dict[str, dict]) -> str:
    # the gate's repair rules are part of what a failure was judged with: a statement refused before them is planned again
    text = json.dumps([sql, sorted((k, (d.get("create_sql") or "")) for k, d in defs.items()), "plan_repair_2"])
    return hashlib.sha1(text.encode()).hexdigest()[:16]


_QCOL = r"(?P<col>(?:[`\"]?[A-Za-z_]\w*[`\"]?\s*\.\s*)?[`\"]?[A-Za-z_]\w*[`\"]?)"
LITERAL_EQ = re.compile(r"(?<![<>!])" + _QCOL + r"\s*(?:=|==)\s*(?:'(?P<s>(?:[^'\\]|''|\\.)*)'|(?P<n>-?\d+)(?![\w.]))", re.I)
LITERAL_IN = re.compile(_QCOL + r"\s+(?:GLOBAL\s+)?IN\s*\(\s*(?:'(?P<s>(?:[^'\\]|''|\\.)*)'|(?P<n>-?\d+)(?![\w.]))", re.I)
_NOT_COL = {"and", "or", "not", "where", "on", "when", "then", "else", "select", "null", "true", "false", "case", "having", "is",
            "prewhere", "limit", "offset", "by"}


IN_EXTRA_VALUES = 2              # values of a literal IN list put on rows beside the first
LITERAL_IN_LIST = re.compile(_QCOL + r"\s+(?:GLOBAL\s+)?IN\s*\(\s*(?P<list>(?:'(?:[^'\\]|'')*'|-?\d+)(?:\s*,\s*(?:'(?:[^'\\]|'')*'|-?\d+))+)\s*\)", re.I)


def literal_in_extras(sql: str, by_table: dict, tables: list[str]) -> list[tuple[str, str, list]]:
    """(table, column, [second value, third, ...]) of every literal `col IN ('a', 'b', ...)` of the statement."""
    from . import typedparams as TP
    aliases = TP.tables_of(sql)
    out = []
    for m in LITERAL_IN_LIST.finditer(sql):
        if m.group("col").split(".")[-1].strip().lower() in _NOT_COL:
            continue
        own = _owner(m.group("col"), aliases, by_table, tables)
        if not own:
            continue
        items = [x.group(1).replace("''", "'") if x.group(1) is not None else int(x.group(2))
                 for x in re.finditer(r"'((?:[^'\\]|'')*)'|(-?\d+)", m.group("list"))]
        spec = next(c for c in by_table[own[0]]["columns"] if (c.get("name") or "").lower() == own[1].lower())
        if len(items) > 1:
            out.append((own[0], spec["name"], items[1:]))
    return out


JOIN_ON = re.compile(_QCOL.replace("?P<col>", "?P<a>") + r"\s*=\s*" + _QCOL.replace("?P<col>", "?P<b>"), re.I)


def _owner(ref: str, aliases: dict, by_table: dict, tables: list[str]) -> tuple[str, str] | None:
    parts = [p.strip('`" ') for p in ref.split(".")]
    col = parts[-1]
    want = [aliases.get(parts[0].lower(), parts[0].lower())] if len(parts) > 1 else tables
    owners = [_bare(t) for t in want if any((c.get("name") or "").lower() == col.lower()
                                             for c in (by_table.get(_bare(t)) or {}).get("columns") or [])]
    return (owners[0], col) if len(owners) == 1 else None


def join_pairs(sql: str, by_table: dict, tables: list[str]) -> list[tuple[tuple[str, str], tuple[str, str]]]:
    """((table, column), (table, column)) of every `a.x = b.y` between two different tables of the statement (a join
    condition, in ON or WHERE), both qualified."""
    from . import typedparams as TP
    aliases = TP.tables_of(sql)
    out = []
    for m in JOIN_ON.finditer(sql):
        if "." not in m.group("a") or "." not in m.group("b"):
            continue
        a, b = _owner(m.group("a"), aliases, by_table, tables), _owner(m.group("b"), aliases, by_table, tables)
        if a and b and a[0] != b[0]:
            out.append((a, b))
    return out


def _join_value(col_type: str):
    """A key value both sides of a join can hold, and the first generated row of a unique key holds."""
    t = re.sub(r"^(?:Nullable|LowCardinality)\((.*)\)$", r"\1", (col_type or "").strip()).lower()
    if t == "uuid":
        return "00000000-0000-4000-8000-000000000001"
    if NUM_TYPE.match(t):
        return 1
    return "codecop-join-1"


IS_NULL = re.compile(_QCOL + r"\s+IS\s+NULL\b", re.I)
SOFT_DELETE = re.compile(r"(?:deleted|archived|removed|discarded|retired|revoked|expired|disabled|terminated)_?(?:at|on|time)$", re.I)


def null_columns(sql: str, by_table: dict, tables: list[str]) -> list[tuple[str, str]]:
    """(table, column) of every `col IS NULL` of the statement (not `IS NOT NULL`) whose column one of its tables' profiles has."""
    from . import typedparams as TP
    aliases = TP.tables_of(sql)
    out: list[tuple[str, str]] = []
    for m in IS_NULL.finditer(sql):
        parts = [p.strip('`" ') for p in m.group("col").split(".")]
        col = parts[-1]
        if m.group("col").split(".")[-1].strip().lower() in _NOT_COL:
            continue
        want = [aliases.get(parts[0].lower(), parts[0].lower())] if len(parts) > 1 else tables
        owners = [_bare(t) for t in want if any((c.get("name") or "").lower() == col.lower()
                                                 for c in (by_table.get(_bare(t)) or {}).get("columns") or [])]
        if len(owners) == 1:
            spec = next(c for c in by_table[owners[0]]["columns"] if (c.get("name") or "").lower() == col.lower())
            out.append((owners[0], spec["name"]))
    return list(dict.fromkeys(out))


def literal_equalities(sql: str, by_table: dict, tables: list[str]) -> list[tuple[str, str, object]]:
    """(table, column, value) of every `col = 'literal'`, `col = 7` and `col IN ('a', ...)` (its first value) of the
    statement whose column one of its tables' profiles has. `NOT IN` (its column word is `NOT`) and `<>` never match."""
    from . import typedparams as TP
    aliases = TP.tables_of(sql)
    out: list[tuple[str, str, object]] = []
    for rx in (LITERAL_EQ, LITERAL_IN):
        for m in rx.finditer(sql):
            parts = [p.strip('`" ') for p in m.group("col").split(".")]
            col = parts[-1]
            if m.group("col").split(".")[-1].strip().lower() in _NOT_COL:
                continue
            want = [aliases.get(parts[0].lower(), parts[0].lower())] if len(parts) > 1 else tables
            owners = []
            for t in want:
                prof = by_table.get(_bare(t))
                if prof and any((c.get("name") or "").lower() == col.lower() for c in prof.get("columns") or []):
                    owners.append(_bare(t))
            if len(owners) != 1:
                continue
            spec = next(c for c in by_table[owners[0]]["columns"] if (c.get("name") or "").lower() == col.lower())
            value: object = m.group("s").replace("''", "'") if m.group("s") is not None else int(m.group("n"))
            out.append((owners[0], spec["name"], value))
    return out


UUID_TEXT = re.compile(r"[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}")


def fits(value, col_type: str) -> bool:
    """Whether a fixture value is one the column's type holds (unknown type: yes). A value it does not hold (text in an
    integer column, '{}' in a date, '' in json) fails the load of the whole table."""
    t = re.sub(r"^(?:Nullable|LowCardinality)\((.*)\)$", r"\1", (col_type or "").strip()).lower()
    if not t or value is None:
        return True
    text = str(value)
    if NUM_TYPE.match(t):
        return (isinstance(value, (int, float)) and not isinstance(value, bool)) or bool(re.fullmatch(r"-?\d+(?:\.\d+)?", text))
    if t == "uuid":
        return bool(UUID_TEXT.fullmatch(text))
    if t.startswith(("date", "timestamp", "time")):
        return bool(re.match(r"\d{4}-\d{2}-\d{2}", text))
    if t.startswith("json"):
        return text[:1] in "{[" and len(text) > 1
    if t.startswith("bool"):
        return text.lower() in ("true", "false", "1", "0", "t", "f")
    return True


def _fixtures(cand: dict, by_table: dict, lcfg: dict, *, sqlite: bool = False) -> None:
    """The equality values of the statement on a few rows of the table each filters, so it selects rows."""
    per: dict[str, list[dict]] = {}
    reused = set()
    if cand.get("reconstruction"):
        for t, table in by_table.items():
            existing = next((f for f in table.get("fixtures") or [] if f.get("id") == cand["finding"]), None)
            if existing:
                per[t] = existing["values"]
                reused.add(t)
    for name, p in (cand.get("baseline_params") or {}).items():
        if p.get("op") not in ("=", "==", "in") or not p.get("column") or not p.get("table"):
            continue
        t = by_table.get(_bare(p["table"]))
        if t is None:
            continue
        spec = next((c for c in t.get("columns") or [] if c.get("name", "").lower() == p["column"].lower()), None)
        value = cand["params"].get(name)
        if p.get("values"):
            value = p["values"][0]
        elif isinstance(value, str) and value.startswith(("{", "[")):
            inner = value[1:-1].strip().strip("'")
            value = int(inner) if re.fullmatch(r"-?\d+", inner) else inner
        if (spec or {}).get("kind") == "unique" and str(p.get("type", "")).lower() in ("uuid",):
            continue            # one row per value: the generator writes this one
        if any(v["column"] == (spec or {}).get("name", p["column"]) for v in per.get(_bare(p["table"]), [])):
            continue
        if not fits(value, ((cand.get("_column_types") or {}).get(_bare(p["table"])) or {}).get(p["column"].lower(), "")):
            continue            # a value the column's type does not hold would fail the whole table's load
        per.setdefault(_bare(p["table"]), []).append({"column": (spec or {}).get("name") or p["column"], "value": value})
    # the statement's own literals too (`status = 'queued'`, `name IN ('admin', ...)`, `kind = 3`): generated data rarely
    # holds the code's words, so a filter on one would select nothing and the baseline would read no row
    for t, col, value in literal_equalities(cand.get("baseline_sql") or "", by_table, [_bare(x) for x in cand.get("tables") or []]):
        if any(v["column"].lower() == col.lower() for v in per.get(t, [])):
            continue
        if not fits(value, ((cand.get("_column_types") or {}).get(t) or {}).get(col.lower(), "")):
            continue
        per.setdefault(t, []).append({"column": col, "value": value})
    if sqlite or cand.get("reconstruction"):
        from .sqlite_fixtures import search_terms
        relevant = {_bare(t): by_table[_bare(t)] for t in cand["tables"] if _bare(t) in by_table}
        for t, col, term in search_terms(cand["baseline_sql"], cand.get("params") or {}, relevant):
            if not any(v["column"] == col for v in per.get(t, [])) and fits(term, cand["_column_types"].get(t, {}).get(col.lower(), "")):
                per.setdefault(t, []).append({"column": col, "value": term})
    # `JOIN b ON b.a_id = a.id`: the fixture rows of the two tables hold one key value, or the join pairs none of them
    for (t1, c1), (t2, c2) in join_pairs(cand.get("baseline_sql") or "", by_table, [_bare(x) for x in cand.get("tables") or []]):
        types1 = ((cand.get("_column_types") or {}).get(t1) or {}).get(c1.lower(), "")
        have = next((v["value"] for v in per.get(t1, []) if v["column"].lower() == c1.lower()), None)
        have = have if have is not None else next((v["value"] for v in per.get(t2, []) if v["column"].lower() == c2.lower()), None)
        value = have if have is not None else _join_value(types1 or ((cand.get("_column_types") or {}).get(t2) or {}).get(c2.lower(), ""))
        if cand.get("reconstruction") and have is None and value == "codecop-join-1":
            # A different text key per scenario prevents unrelated joins and collisions on compound keys.
            value = "codecop-join-" + cand["finding"]
        for t, c in ((t1, c1), (t2, c2)):
            spec = next((x for x in by_table[t].get("columns") or [] if (x.get("name") or "").lower() == c.lower()), None)
            if (spec or {}).get("kind") == "unique":
                continue        # one row per value: the generator's first row holds it (_join_value takes that value)
            if any(v["column"].lower() == c.lower() for v in per.get(t, [])):
                continue
            if fits(value, ((cand.get("_column_types") or {}).get(t) or {}).get(c.lower(), "")):
                per.setdefault(t, []).append({"column": (spec or {}).get("name") or c, "value": value})
    # `deleted_at IS NULL`, `organization_id IS NULL`: the fixture rows hold NULL there, or they never satisfy the rest of
    # the statement ("parameters match no rows"); a soft-delete column is mostly NULL anyway
    for t, col in null_columns(cand.get("baseline_sql") or "", by_table, [_bare(x) for x in cand.get("tables") or []]):
        typ = ((cand.get("_column_types") or {}).get(t) or {}).get(col.lower(), "")
        if typ.startswith(("UInt", "Int", "String", "DateTime", "Date", "UUID", "LowCardinality(String", "Float", "Bool", "Array", "Map")):
            continue            # a ClickHouse column that is not Nullable holds no NULL: the predicate never holds
        if any(v["column"].lower() == col.lower() for v in per.get(t, [])):
            continue
        per.setdefault(t, []).append({"column": col, "value": None})
        spec = next((c for c in by_table[t].get("columns") or [] if (c.get("name") or "").lower() == col.lower()), None)
        if spec is not None and SOFT_DELETE.search(col):
            spec["null_fraction"] = max(float(spec.get("null_fraction") or 0), 0.9)
    for t, values in per.items():
        if t in reused:
            continue
        by_table[t].setdefault("fixtures", []).append({"id": cand["finding"], "values": values, "share": float(lcfg["fixture_share"]),
                                                       "min_rows": int(lcfg["fixture_min_rows"]),
                                                       "basis": "baseline pass: the statement's parameter values on a few rows"})
    # `status IN ('queued', 'running', 'suspended')`: the second and third values too, each on rows of their own with the
    # statement's other values, so the list selects more than one value's rows; a list parameter's other values likewise
    extras = [(t, col, more[:IN_EXTRA_VALUES]) for t, col, more in
              literal_in_extras(cand.get("baseline_sql") or "", by_table, [_bare(x) for x in cand.get("tables") or []])]
    for param, more in baseline_lists.extra_values(cand, PARAM_TOKEN):
        t = _bare(param["table"])
        if t not in by_table:
            continue
        # A bind's column is normalized, but fixture names must match the actual DDL.
        col = next((c["name"] for c in by_table[t].get("columns") or [] if c["name"].lower() == param["column"].lower()), None)
        if col:
            extras.append((t, col, more))
    i = 1
    for t, col, more in extras:
        base_values = per.get(t) or []
        # Keep the combined size of the additional fixtures bounded by the request,
        # with at least one matching row per key. Large lists must not crowd out other queries.
        share = float(lcfg["fixture_share"]) / max(1, len(more))
        rows = max(1, int(lcfg["fixture_min_rows"]) // max(1, len(more)))
        for v in more:
            i += 1
            if not fits(v, ((cand.get("_column_types") or {}).get(t) or {}).get(col.lower(), "")):
                continue
            vals = [x for x in base_values if x["column"].lower() != col.lower()] + [{"column": col, "value": v}]
            by_table[t].setdefault("fixtures", []).append({"id": f"{cand['finding']}#{i}", "values": vals,
                                                           "share": share, "min_rows": rows,
                                                           "basis": "baseline pass: another value of the statement's IN list"})


# ---------------------------------------------------------------------------- the stage file

def load(out_dir: Path) -> dict | None:
    try:
        return json.loads((Path(out_dir) / FILE).read_text())
    except (OSError, ValueError):
        return None


def gate_of(out_dir: Path) -> dict:
    """finding -> the plan gate's last result for it ({ok, class, reason, error, fingerprint})."""
    return ((load(out_dir) or {}).get("gate") or {})


def save(out_dir: Path, doc: dict, gate: dict | None = None) -> None:
    """baseline.json: the pass's statements and, merged over the file's earlier results, the plan gate's."""
    prev = load(out_dir) or {}
    merged = dict(prev.get("gate") or {})
    merged.update(gate or {})
    doc = {**doc, "gate": merged}
    if gate:
        for e in doc.get("statements") or []:
            g = merged.get(e.get("finding"))
            if e.get("state") == "candidate" and g and not g.get("ok"):
                e.update(state="does_not_plan", reason=g.get("reason") or "does_not_plan", error_class=g.get("class"),
                         detail=(g.get("error") or "")[:300])
    doc["summary"] = summary(doc)
    (Path(out_dir) / FILE).write_text(json.dumps(doc, indent=1, ensure_ascii=False))


def summary(doc: dict) -> dict:
    st = doc.get("statements") or []
    states = Counter(e.get("state") for e in st)
    reasons = Counter(e.get("reason") for e in st if e.get("state") not in ("candidate",)) + Counter((doc.get("skipped") or {}).values())
    classes = Counter(e.get("error_class") for e in st if e.get("state") == "does_not_plan" and e.get("error_class"))
    return {"statements": len(st), "sites": sum(len(e.get("site_ids") or []) for e in st), "states": dict(states),
            "reasons": dict(reasons.most_common()), "does_not_plan": dict(classes.most_common())}


def plan_marks(doc: dict | None) -> dict[str, dict]:
    """call-site id -> `plan` for the inventory (coverage.py's plan-gate hook): {ok: True} for a statement that planned,
    {ok: False, reason, class} for one that did not plan or whose parameter nothing types."""
    gate = (doc or {}).get("gate") or {}
    out: dict[str, dict] = {}
    for e in (doc or {}).get("statements") or []:
        mark = None
        if e.get("state") == "does_not_plan":
            mark = {"ok": False, "reason": "table_not_pulled" if e.get("reason") == "table_not_pulled" else "does_not_plan",
                    "class": e.get("error_class") or ("table_not_pulled" if e.get("reason") == "table_not_pulled" else "other")}
        elif e.get("state") == "not_measured" and e.get("reason") == "parameter_not_typed":
            mark = {"ok": False, "reason": "parameter_not_typed", "class": "stand_in_type"}
        elif e.get("state") == "candidate" and (gate.get(e.get("finding")) or {}).get("ok"):
            mark = {"ok": True}
            if (gate.get(e.get("finding")) or {}).get("repairs"):
                mark["repaired"] = True     # planned once the gate repaired its assembled schema or a stand-in (planrepair.py)
        if mark is not None:
            mark["finding"] = e.get("finding")
            for sid in e.get("site_ids") or []:
                if not (out.get(str(sid)) or {}).get("ok"):        # one variant of a family that plans is enough
                    out[str(sid)] = mark
    return out


# ---------------------------------------------------------------------------- outcomes of what was not measured

NEXT_STEP = {"table_not_pulled": "pull_its_database", "table_in_other_database": "pull_its_database",
             "column": "update_definition", "piece": "attach_piece_to_statement", "template_text": "none_codecop_side",
             "stand_in_type": "typed_parameters", "parameter_not_typed": "typed_parameters", "run_time_parts_in_text": "statement_families",
             "no_statement_text": "statement_families", "does_not_parse": "none_codecop_side", "no_table_definition": "check_statement_context",
             "other": "none_codecop_side"}


def unjudged(doc: dict | None) -> list[dict]:
    """One not-judged outcome per call site the pass could not measure, with one reason and one next step:
    [{id, state, reason, from, evidence: {class, detail, finding, next_step}}]."""
    out = []
    for e in (doc or {}).get("statements") or []:
        if e.get("state") not in ("does_not_plan", "not_measured") or e.get("family_variant"):
            continue            # a family's variant: the family's roll-up says what happened to its site
        reason = "does_not_plan" if e["state"] == "does_not_plan" and e.get("reason") != "table_not_pulled" else (e.get("reason") or "does_not_plan")
        # the shared vocabulary's codes (coverage_reasons.py)
        reason = {"run_time_parts_in_text": "run_time_parts", "no_table_definition": "no_base_table"}.get(reason, reason)
        cls = e.get("error_class") or e.get("reason") or "other"
        for sid in e.get("site_ids") or []:
            out.append({"id": sid, "state": "not_judged", "reason": reason, "from": "sandbox" if e["state"] == "does_not_plan" else "run",
                        "file": (e.get("site") or {}).get("file", ""), "line": (e.get("site") or {}).get("line", 0),
                        "evidence": {"class": cls, "finding": e.get("finding"), "detail": (e.get("detail") or "")[:200],
                                     "next_step": NEXT_STEP.get(cls, "none_codecop_side")}})
    return out
