"""Writes as statements: INSERT, UPDATE, DELETE, upserts and INSERT ... SELECT benchmarked like reads, with no agent.

Discovery finds every write and, until this module, none was ever benchmarked (writes are a large share of the
sites and of PostgreSQL executions in a typical application). Each write statement of the run's engine whose text is fixed in the code
(literal, constant, a .sql file, or discover's ORM translation whose run-time parts are only values) becomes a candidate
of its own, `W-001`, made runnable by rule:

  text        driver placeholders (`?`, `%s`, `%(name)s`, `:name`) and ORM value slots (`«expr»` beside a comparison, in a
              VALUES list or a SET) become `$n`; a «…» that is a whole condition, a column list or a table chosen per
              call is a run-time part, and the site says so (`write_has_run_time_parts`)
  slots       what each `$n` is: a value compared with a column (`where`), a value written to a column (`set`, `insert`,
              `conflict`), a LIMIT, or none of these (`other`); read from the parsed statement (sqlglot)
  values      chosen in the sandbox when it runs (writebench.py): a `where` value from a row the table holds (so the
              statement touches rows, as it does in production), a written value copied from such a row, a fresh one
              for a column a unique index or the primary key holds; tried on a few rows until the statement touches one
  variants    "UPDATE/DELETE with no usable index for its predicate": an index on the predicate's equality columns, then
              its range column, when no index of the table starts with them (rule `write_no_usable_index`); the insert
              side of the index is measured as for any index (writecost.py)

What decides (outcome, read by blockers.candidate_outcome): every run is inside a transaction that is rolled back (on
ClickHouse, which has none, on an empty or copied table), so the sandbox's rows are the same for the baseline and every
variant. A variant counts only when its final table state and RETURNING output equal the baseline's (`same_final_state`)
and it touches fewer pages; then its cost: rows read, WAL / bytes written, time. A write whose predicate reaches the rows
it changes through an index, or a single-row INSERT, is at the floor: "nothing to gain, measured".

writes.json (FILE) holds the plan: per write call site the candidate it became or why not (one reason, one next step).
Settings under `[writes]` in codecop.toml (DEFAULTS).
"""

from __future__ import annotations

import copy
import hashlib
import re
from collections import Counter
from datetime import datetime, timezone

import sqlglot
from sqlglot import exp

FILE = "writes.json"
SCHEMA_VERSION = 1
STATEMENTS = ("insert", "update", "delete")
DEFAULTS = {
    "build": True,              # make write candidates at all
    "max_candidates": 3000,     # the most write candidates one bench makes (heaviest measured first, then by call sites)
    "limit_value": 50,          # a LIMIT whose value is a parameter runs with this many
    "probe_rows": 6,            # rows tried for the values of a WHERE before the statement is said to touch nothing
    "array_items": 3,           # items of an array parameter (`= ANY($1)`)
    "floor_rows": 200,          # a write that scans at most this many rows beyond the rows it changes is at the floor
    "index_rule": True,         # propose an index for an UPDATE/DELETE whose predicate no index serves
    "roles": "migration",       # comma list of call-site roles to leave out; migrations, seeds and backfills run once: nothing to
                                # gain there, so they are not benchmarked ("" benchmarks every non-test role)
    "shape_sites": 5,           # the hottest write sites whose evaluated builder gave several statements (evalbuild.py): each of
    "shapes_per_site": 3,       # up to this many shapes measured; the other sites measure their first shape only
}
# Why a write call site has no write candidate: exactly one reason, one next step (the shared vocabulary's wording)
REASONS = {
    "write_other_engine": "scan_with_its_engine",                 # the write is for another engine than this run's
    "write_engine_not_benchmarkable": "none_codecop_side",           # an engine CodeCop has no sandbox for (MySQL, ...)
    "write_no_statement_text": "ask_agent_for_statement",         # no SQL text at the site
    "write_has_run_time_parts": "ask_agent_for_statement",        # a «…» that is not a value: a condition, columns, a table
    "write_does_not_parse": "none_codecop_side",                     # the parser does not take the statement
    "write_table_not_defined": "pull_its_database",               # a table it writes has no definition in catalog or schema
    "write_role_left_out": "change_writes_roles_setting",         # its role is in [writes] roles
    "write_over_max": "raise_writes_max_candidates",              # over [writes] max_candidates
    "write_same_as_another": "none",                              # the same text as another site's candidate (shares its outcome)
    "write_engine_not_run": "none_codecop_side",                  # MongoDB: a write is measured as a loop's per-item write only
}
WORDS = {
    "write_other_engine": "a write for another engine than this run's",
    "write_engine_not_benchmarkable": "a write on an engine CodeCop has no sandbox for",
    "write_no_statement_text": "no SQL text at the call site",
    "write_has_run_time_parts": "a part of the statement is only known at run time",
    "write_does_not_parse": "the statement does not parse",
    "write_table_not_defined": "a table it writes is in neither the pulled catalog nor the repository's schema",
    "write_role_left_out": "its role is left out ([writes] roles)",
    "write_over_max": "over [writes] max_candidates",
    "write_same_as_another": "the same statement as another call site",
    "write_engine_not_run": "a write on this engine is measured only as a loop's per-item write, not alone",
}
# outcome reasons of a benchmarked write (blockers.STATES vocabulary; the ones below are new)
OUTCOME_REASONS = {
    "nothing_to_gain": ("write_at_floor", "write_runs_once"),
    "blocked": ("write_state_differs",),
    "not_judged": ("write_state_not_compared", "write_touches_no_rows", "write_not_replayable"),
}
NEXT_STEP = {"write_at_floor": "none", "write_runs_once": "none", "write_state_differs": "read_the_variant_by_hand",
             "write_state_not_compared": "none_codecop_side", "write_touches_no_rows": "add_fixture_rows",
             "write_not_replayable": "none_codecop_side"}
ONE_OFF_ROLES = ("migration", "script")      # a write that runs once: an index never pays for itself
DIALECT = {"postgres": "postgres", "sqlite": "sqlite", "clickhouse": "clickhouse"}
INV_FRAGMENT = re.compile(r"«([^«»]*)»")
VALUE_BEFORE = re.compile(r"(?:=|<>|!=|<=|>=|<|>|\bLIKE|\bILIKE|\bIN|\bANY|\bALL|\bVALUES|\bSET\s+[\w\".]+\s*=)\s*\(?\s*$|[(,]\s*$", re.I)
LIMIT_BEFORE = re.compile(r"\b(LIMIT|OFFSET)\s*$", re.I)
VALUE_INNER = re.compile(r"[\w.]+\(\)|(?:[\w.]+\()*[\w.]+(?:\[[\w.'\"]+\])*(?:\.\w+)*\)*")
# one value computed by an expression (`new Date()`, `a ?? b`, `hash(x, y)`): no object, spread, label, callback or `undefined`
# (an ORM leaves a column out for `undefined`, so such a part decides the columns, not a value)
VALUE_EXPR = re.compile(r"(?!\.\.\.|columns of\b|optional\b|[\w$]+\s*:)[^{}`;]{1,200}")


def value_inner(inner: str) -> bool:
    if inner.startswith("...") or inner.startswith("columns of"):
        return False
    if VALUE_INNER.fullmatch(inner):
        return True
    return bool(VALUE_EXPR.fullmatch(inner)) and "=>" not in inner and not re.search(r"\bundefined\b", inner) and \
        all(inner.count(a) == inner.count(b) for a, b in ("()", "[]")) and not inner.startswith("[")
DRIVER = re.compile(r"%\((\w+)\)s|%s|(?<![:\w]):([A-Za-z_]\w*)\b(?!\s*\()|\?(?![?|&])|\$(\d+)|@(\w+)\b")
PG_CASTS = re.compile(r"::\s*[A-Za-z_][\w ]*(?:\[\])?")


def settings_of(config: dict | None) -> dict:
    out = dict(DEFAULTS)
    for k, d in DEFAULTS.items():
        v = (config or {}).get(k)
        if v is None:
            continue
        if isinstance(d, bool):
            if isinstance(v, bool):
                out[k] = v
        elif isinstance(d, str):
            if isinstance(v, str):
                out[k] = v
        elif isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
            out[k] = type(d)(v)
    return out


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def bare(name: str) -> str:
    return re.sub(r"[`\"\[\]]", "", name or "").split(".")[-1].lower()


# ---------------------------------------------------------------------------- the statement's text with $n

def _quoted_spans(sql: str):
    """(start, end, quoted) pieces of `sql`: quoted when inside a string literal, a quoted identifier or a comment."""
    i, n, start = 0, len(sql), 0
    while i < n:
        ch = sql[i]
        if ch in "'\"`":
            if start < i:
                yield start, i, False
            j = i + 1
            while j < n:
                if sql[j] == ch:
                    if j + 1 < n and sql[j + 1] == ch:
                        j += 2
                        continue
                    break
                j += 1
            yield i, min(j + 1, n), True
            i = start = j + 1
            continue
        if sql.startswith("--", i):
            if start < i:
                yield start, i, False
            j = sql.find("\n", i)
            j = n if j < 0 else j
            yield i, j, True
            i = start = j
            continue
        i += 1
    if start < n:
        yield start, n, False


def write_text(site: dict, engine: str, cfg: dict | None = None) -> tuple[str | None, list[str], str]:
    """The write as the sandbox runs it, every value it takes as `$n`: (sql, notes, why_not as a REASONS code).

    A ClickHouse `{name:Type}` parameter is kept as it is (it carries its type); every other placeholder becomes `$n`."""
    cfg = settings_of(cfg)
    sql = site.get("sql") or ""
    if not sql.strip():
        return None, [], "write_no_statement_text"
    notes: list[str] = []
    # SQLAlchemy's `col(Model.column).in_(values)` (and `Model.column.in_(...)`) as discover writes it: a list parameter
    ins = 0

    def in_list(m: re.Match) -> str:
        nonlocal ins
        ins += 1
        return f"{m.group(1)} {'<> ALL' if m.group(2) == 'not_in_' else '= ANY'}(«{m.group(3).strip() or 'values'}»)"
    sql = re.sub(r"«\s*(?:col\()?\s*\w+\.(\w+)\s*\)?\s*\.(in_|not_in_)\(([^«»()]*(?:\([^«»()]*\))?[^«»()]*)\)\s*»", in_list, sql)
    if ins:
        notes.append("an ORM `.in_(values)` runs as `= ANY($n)` with a list of values")
    # an ORM upsert of a list of rows (`.insert(t).values(rows).onConflictDoUpdate(...)`): its columns are not in the text,
    # but every one is named by the conflict key and the update (`col = excluded.col`). It runs as one row of the list
    m = re.match(r"(?is)(\s*INSERT\s+INTO\s+\S+\s*)\(\s*«columns of [^»]*»\s*\)\s*VALUES\s*\(\s*«[^»]*»\s*\)(\s*ON\s+CONFLICT\s*\(([^)]*)\)\s*DO\s+UPDATE\s+SET\s+(.*))$", sql)
    if m:
        sets = re.findall(r"(\"?\w+\"?)\s*=\s*excluded\.(\"?\w+\"?)\s*(?:,|$)", m.group(4).strip(), re.I)
        keys = [k.strip() for k in m.group(3).split(",") if k.strip()]
        if sets and all(a.strip('"') == b.strip('"') for a, b in sets) and len(sets) == m.group(4).count("=") and \
                all(re.fullmatch(r"\"?\w+\"?", k) for k in keys):
            cols = keys + [a for a, _ in sets if a not in keys]
            sql = f"{m.group(1)}({', '.join(cols)}) VALUES ({', '.join(f'${i}' for i in range(1, len(cols) + 1))}){m.group(2)}"
            notes.append("an ORM's list of rows runs as one row: the conflict key's columns and the updated ones")
    if "«" in sql:
        out, last, n = [], 0, 0
        taken = {int(x) for x in re.findall(r"\$(\d+)", sql)}
        n = max(taken) if taken else 0
        for m in INV_FRAGMENT.finditer(sql):
            before = sql[last:m.start()]
            inner = m.group(1).strip()
            if not value_inner(inner) or inner.count("(") != inner.count(")") or inner.startswith("**"):
                return None, [], "write_has_run_time_parts"
            if re.search(r"(?is)\bINSERT\s+INTO\s+[^\s(]+\s*\([^()]*$", "".join(out) + before):
                return None, [], "write_has_run_time_parts"         # in the column list: a column chosen at run time
            if LIMIT_BEFORE.search(before):
                out.append(before + str(int(cfg["limit_value"])))
                notes.append(f"{LIMIT_BEFORE.search(before).group(1).upper()} «{inner[:40]}» run as {int(cfg['limit_value'])} ([writes] limit_value)")
            elif VALUE_BEFORE.search(before):
                n += 1
                out.append(before + f"${n}")
            else:
                return None, [], "write_has_run_time_parts"
            last = m.end()
        out.append(sql[last:])
        sql = "".join(out)
        if site.get("resolution") in ("orm", "template"):
            notes.append("the ORM call's SQL as CodeCop translated it; every value it passes is a parameter")
    if "«" in sql or "»" in sql or re.search(r"\{\{|\{%|\$\{", sql):
        return None, [], "write_has_run_time_parts"
    if engine == "clickhouse" and re.search(r"\{\w+\s*:\s*[^{}]+\}", sql) and not re.search(r"\$\d+|\?", sql):
        return sql, notes, ""
    sql = re.sub(r"(?<![\w?])\?(\d+)\b", r"$\1", sql)       # SQLite's numbered `?1` is `$1`
    # driver placeholders, outside quotes, numbered in order of appearance (a repeated name keeps its number)
    has_dollar = bool(re.search(r"\$\d+", sql))
    out, names, n = [], {}, 0
    # Match the read planner for ORM translations. Preserve literal SQL and quoted spans.
    reserved = site.get("tables") if engine == "postgres" and site.get("resolution") == "orm" else None
    for a, b, quoted in _quoted_spans(sql):
        part = sql[a:b]
        if quoted:
            out.append(part)
            continue
        if reserved:
            from .baseline import quote_reserved
            part = quote_reserved(part, reserved)
        pos = 0
        for m in DRIVER.finditer(part):
            if m.group(3) is not None:
                if not has_dollar:
                    continue
                out.append(part[pos:m.start()] + m.group(0))
                pos = m.end()
                continue
            if has_dollar:
                continue          # a statement written with $n keeps its own numbers; nothing else is a placeholder
            if m.group(0).startswith(":") and m.start() > 0 and part[m.start() - 1] == ":":
                continue          # `::type` is a cast, never a name
            key = m.group(1) or m.group(2) or m.group(4)
            if key and key in names:
                num = names[key]
            else:
                n += 1
                num = n
                if key:
                    names[key] = num
            out.append(part[pos:m.start()] + f"${num}")
            pos = m.end()
        out.append(part[pos:])
    text = "".join(out)
    if n and not has_dollar:
        notes.append("the driver's placeholders read as $n")
    return text, notes, ""


def _evaluated_texts(site: dict, engine: str, cfg: dict) -> list[tuple[str, list[str], str]]:
    """Every statement builder evaluation (evalbuild.py) took for the site that runs as a write: (sql, notes, condition)."""
    out = []
    for ev in site.get("evaluated") or []:
        sql, notes, _why = write_text({**site, "sql": ev.get("sql") or "", "resolution": "literal"}, engine, cfg)
        if sql is not None and sql not in {o[0] for o in out}:
            out.append((sql, notes + [f"the statement the code built when run with sample inputs ({ev.get('condition') or ''}; "
                                      f"{ev.get('function') or ''}, builder evaluated)"], ev.get("condition") or ""))
    return out


def _evaluated_text(site: dict, engine: str, cfg: dict, why: str) -> tuple[str | None, list[str], str]:
    got = _evaluated_texts(site, engine, cfg)
    return (got[0][0], got[0][1], "") if got else (None, [], why)


# ---------------------------------------------------------------------------- what the statement does

def _parseable(sql: str) -> tuple[str, dict[str, int]]:
    """`$n` -> `:codecop_pN` (sqlglot reads `$1,$2` as a dollar-quoted string), ClickHouse `{x:T}` -> `:codecop_x`."""
    names: dict[str, int] = {}

    def num(m: re.Match) -> str:
        names[f"codecop_p{m.group(1)}"] = int(m.group(1))
        return f" :codecop_p{m.group(1)} "
    text = re.sub(r"\$(\d+)", num, sql)
    text = re.sub(r"\{(\w+)\s*:\s*[^{}]+\}", lambda m: f" :codecop_c_{m.group(1)} ", text)
    return text, names


def parse(sql: str, engine: str):
    text, _ = _parseable(sql)
    try:
        tree = sqlglot.parse_one(text, read=DIALECT.get(engine, "postgres"))
    except Exception:       # noqa: BLE001 - a statement the parser does not take gives no shape
        return None
    return tree


def _slot_of(node) -> str | None:
    """The `$n` (as 'pN') or ClickHouse name (as 'c_x') a node is, through casts, ANY() and parentheses."""
    while isinstance(node, (exp.Paren, exp.Cast, exp.TryCast, exp.Any, exp.All)):
        node = node.this
    if isinstance(node, exp.Placeholder) and str(node.this or "").startswith("codecop_"):
        return str(node.this)[len("codecop_"):]
    return None


def _table_name(t: exp.Table) -> str:
    parts = [p.name for p in (t.args.get("catalog"), t.args.get("db"), t.this) if p is not None and getattr(p, "name", None)]
    return ".".join(parts)


def _aliases(tree) -> dict[str, str]:
    out: dict[str, str] = {}
    for t in tree.find_all(exp.Table):
        name = _table_name(t)
        if not name:
            continue
        out.setdefault(bare(name), name)
        if t.alias:
            out[t.alias.lower()] = name
    ctes = {c.alias.lower() for c in tree.find_all(exp.CTE) if c.alias}
    for c in ctes:
        out.pop(c, None)
    return out



def _conflict_key(key) -> str:
    """One key of ON CONFLICT (...): a column's name, or the SQL of an expression (`sha256(url::bytea)`) as the
    unique index has it; an expression is never a column name to quote."""
    inner = key.this if isinstance(key, exp.Ordered) else key
    if isinstance(inner, (exp.Column, exp.Identifier)):
        return inner.name
    return inner.sql(dialect="postgres")


def analyse(sql: str, engine: str) -> dict | None:
    """What a write does, from its parsed text. None when it does not parse as a write.

    {kind: insert_values | insert_multi | insert_select | upsert | update | delete | ch_mutation, target, tables (every
    table it names, CTEs left out), slots: {pN: {role, table, column, op}}, returning, conflict: [cols], where: text of
    the target's WHERE (UPDATE / DELETE), key: {eq: [...], range: [...]} the target's predicate columns, set_columns}"""
    tree = parse(sql, engine)
    if tree is None or (getattr(exp, "Block", None) is not None and isinstance(tree, exp.Block)):
        return None     # (several statements, a migration's `ALTER TABLE ...; UPDATE ...`: not one write EXPLAIN can run)
    root = tree
    if isinstance(root, exp.With):
        root = root.this
    writes = [n for n in tree.walk() if isinstance(n, (exp.Insert, exp.Update, exp.Delete))]
    alter_mut = engine == "clickhouse" and re.match(r"^\s*ALTER\s+TABLE\s+\S+\s+(?:ON\s+CLUSTER\s+\S+\s+)?(UPDATE|DELETE)\b", sql, re.I)
    if not writes and not alter_mut:
        return None
    aliases = _aliases(tree)
    ctes = {c.alias.lower() for c in tree.find_all(exp.CTE) if c.alias}
    info: dict = {"slots": {}, "returning": False, "conflict": [], "where": "", "key": {"eq": [], "range": [], "in": []}, "set_columns": [],
                  "tables": sorted({n for k, n in aliases.items() if k == bare(n) and bare(n) not in ctes})}
    if alter_mut:
        m = re.match(r"^\s*ALTER\s+TABLE\s+(\S+)", sql, re.I)
        info.update(kind="ch_mutation", target=re.sub(r"[`\"]", "", m.group(1)), mutation=alter_mut.group(1).lower())
        return info
    main = root if isinstance(root, (exp.Insert, exp.Update, exp.Delete)) else writes[0]
    tgt = main.this
    if isinstance(tgt, exp.Schema):
        cols = [c.name for c in tgt.expressions if isinstance(c, (exp.Identifier, exp.Column))]
        tgt = tgt.this
    else:
        cols = []
    if not isinstance(tgt, exp.Table):
        return None
    target = _table_name(tgt)
    info["target"] = target
    if bare(target) not in [bare(t) for t in info["tables"]]:
        info["tables"].append(target)
    tgt_alias = (tgt.alias or "").lower()

    def table_of(col: exp.Column, default: str) -> str:
        q = (col.table or "").lower()
        if q:
            return aliases.get(q, q)
        return default

    def default_table(node) -> str:
        sel = node.find_ancestor(exp.Select)
        if sel is not None and sel is not main:
            froms = [t for t in sel.find_all(exp.Table) if t.find_ancestor(exp.Select) is sel]
            if len(froms) == 1:
                return _table_name(froms[0])
        return target

    slots = info["slots"]
    if isinstance(main, exp.Insert):
        src = main.expression
        info["returning"] = main.args.get("returning") is not None
        conflict = main.args.get("conflict")
        if isinstance(src, exp.Values):
            rows = [t for t in src.expressions if isinstance(t, exp.Tuple)]
            info["kind"] = "insert_values" if len(rows) <= 1 else "insert_multi"
            for row in rows:
                for i, v in enumerate(row.expressions):
                    s = _slot_of(v)
                    if s and i < len(cols):
                        slots.setdefault(s, {"role": "insert", "table": target, "column": cols[i]})
        elif src is None:
            info["kind"] = "insert_batch"       # `INSERT INTO t (cols)`: the client sends the rows (a driver's batch)
        elif src is not None:
            info["kind"] = "insert_select"
            sel = src if isinstance(src, exp.Select) else src.find(exp.Select)
            if sel is not None:
                for i, e in enumerate(sel.expressions):
                    s = _slot_of(e.this if isinstance(e, exp.Alias) else e)
                    if s and i < len(cols):
                        slots.setdefault(s, {"role": "insert", "table": target, "column": cols[i]})
        if conflict is not None:
            info["kind"] = "upsert"
            info["conflict"] = [_conflict_key(c) for c in (conflict.args.get("conflict_keys") or []) if hasattr(c, "name")]
            info["conflict_action"] = "update" if conflict.args.get("action") is not None and "UPDATE" in conflict.sql().upper() else "nothing"
            for e in conflict.find_all(exp.EQ):
                if isinstance(e.this, exp.Column):
                    s = _slot_of(e.expression)
                    if s:
                        slots.setdefault(s, {"role": "set", "table": target, "column": e.this.name})
    elif isinstance(main, exp.Update):
        info["kind"] = "update"
        info["returning"] = main.args.get("returning") is not None
        for e in main.expressions or []:
            if isinstance(e, exp.EQ) and isinstance(e.this, exp.Column):
                info["set_columns"].append(e.this.name)
                s = _slot_of(e.expression)
                if s:
                    slots.setdefault(s, {"role": "set", "table": target, "column": e.this.name})
    else:
        info["kind"] = "delete"
        info["returning"] = main.args.get("returning") is not None
    where = main.args.get("where")
    if where is not None and not isinstance(main, exp.Insert):
        info["where"] = where.this.sql(dialect=DIALECT.get(engine, "postgres"))
        if not main.args.get("from") and not main.args.get("using") and not main.args.get("from_"):
            info["probe_sql"] = _probe_sql(main, where, tgt, engine)
        mine = {tgt_alias, bare(target)} - {""}
        info["row_conditions"] = _row_conditions(where.this, mine, engine)
        for c in _conjuncts(where.this):
            col, other, op = _compare(c)
            if col is None:
                continue
            q = (col.table or "").lower()
            if q and q not in mine:
                continue
            if other is not None and isinstance(_strip(other), exp.Column):
                continue
            if op == "eq":
                info["key"]["eq"].append(col.name)
            elif op == "in":
                info["key"]["in"].append(col.name)
            elif op == "range":
                info["key"]["range"].append(col.name)
    # every other placeholder: compared with a column (where), a LIMIT, or other
    for node in tree.walk():
        if isinstance(node, (exp.Limit, exp.Offset)):
            s = _slot_of(node.expression if node.expression is not None else node.this)
            if s:
                slots.setdefault(s, {"role": "limit"})
            continue
        col, other, op = _compare(node)
        if col is None or other is None:
            continue
        s = _slot_of(other)
        if s:
            slots.setdefault(s, {"role": "where", "table": table_of(col, default_table(node)), "column": col.name, "op": op,
                                 **({"array": True} if isinstance(_strip(other), (exp.Any, exp.All)) or op == "in_array" else {})})
    for p in tree.find_all(exp.Placeholder):
        s = str(p.this or "")
        if s.startswith("codecop_"):
            slots.setdefault(s[len("codecop_"):], {"role": "other"})
    return info


def _row_conditions(cond, mine: set[str], engine: str) -> list[dict]:
    """Conditions of the write's WHERE on its own table that a value set on a row meets: `col IS NULL`, `col = 'lit'`,
    `col IN ('a', ...)`, a boolean column alone or negated. [{column, value (SQL text)}]: the sandbox sets them on the row
    it runs the write on, inside the rolled-back transaction, when no generated row meets them (writebench)."""
    out = []
    d = DIALECT.get(engine, "postgres")
    for c in _conjuncts(cond):
        c = _strip(c) if isinstance(c, exp.Paren) else c
        col, val = None, None
        if isinstance(c, exp.Is) and isinstance(_strip(c.this), exp.Column) and isinstance(c.expression, exp.Null) and not c.args.get("negate"):
            col, val = _strip(c.this), "NULL"
        elif isinstance(c, exp.EQ) and isinstance(_strip(c.this), exp.Column) and isinstance(_strip(c.expression), (exp.Literal, exp.Boolean)):
            col, val = _strip(c.this), _strip(c.expression).sql(dialect=d)
        elif isinstance(c, exp.In) and isinstance(_strip(c.this), exp.Column) and c.expressions and isinstance(c.expressions[0], (exp.Literal, exp.Boolean)):
            col, val = _strip(c.this), c.expressions[0].sql(dialect=d)
        elif isinstance(c, exp.Column):
            col, val = c, "TRUE"
        elif isinstance(c, exp.Not) and isinstance(_strip(c.this), exp.Column):
            col, val = _strip(c.this), "FALSE"
        if col is None or not isinstance(col.this, exp.Identifier):
            continue
        if col.table and col.table.lower() not in mine:
            continue
        out.append({"column": col.name, "value": val})
    return out


def _probe_sql(main, where, tgt: exp.Table, engine: str) -> str | None:
    """`SELECT * FROM <target> WHERE <its WHERE, each comparison of a column with a value parameter made TRUE>`: the rows
    that meet every other condition of the write, so the values chosen from them make the write touch rows. Other
    parameters stay `$n`. None when it cannot be written."""
    def drop(node):
        col, other, _ = _compare(node)
        if col is not None and other is not None and _slot_of(other):
            return exp.true()
        return node
    try:
        cond = where.this.copy().transform(drop)
        t = tgt.copy()
        text = f"SELECT * FROM {t.sql(dialect=DIALECT.get(engine, 'postgres'))} WHERE {cond.sql(dialect=DIALECT.get(engine, 'postgres'))}"
    except Exception:       # noqa: BLE001
        return None
    return re.sub(r":codecop_p(\d+)", r"$\1", text)


def _strip(node):
    while isinstance(node, (exp.Paren, exp.Cast, exp.TryCast)):
        node = node.this
    return node


def _conjuncts(node) -> list:
    node = _strip(node) if isinstance(node, exp.Paren) else node
    if isinstance(node, exp.And):
        return _conjuncts(node.this) + _conjuncts(node.expression)
    return [node]


def _compare(node) -> tuple:
    """(column, other side, op) of a comparison of one column, else (None, None, None). op: eq | in | range | like."""
    if isinstance(node, (exp.EQ, exp.NullSafeEQ)):
        op = "eq"
    elif isinstance(node, (exp.GT, exp.GTE, exp.LT, exp.LTE)):
        op = "range"
    elif isinstance(node, (exp.Like, exp.ILike)):
        op = "like"
    elif isinstance(node, exp.In):
        col = _strip(node.this)
        if isinstance(col, exp.Column):
            q = node.args.get("query")
            vals = node.expressions or []
            if len(vals) == 1:
                return col, vals[0], "in"
            return col, (q if q is not None else None), "in"
        return None, None, None
    elif isinstance(node, exp.NEQ):
        op = "neq"
    else:
        return None, None, None
    a, b = _strip(node.this), _strip(node.expression)
    if isinstance(a, exp.Column) and not isinstance(b, exp.Column):
        return a, node.expression, ("in_array" if op == "eq" and isinstance(_strip(node.expression), (exp.Any, exp.All)) and False else op)
    if isinstance(b, exp.Column) and not isinstance(a, exp.Column):
        flip = {"range": "range"}.get(op, op)
        return b, node.this, flip
    if isinstance(a, exp.Column) and isinstance(b, exp.Column):
        return a, node.expression, op
    return None, None, None


# ---------------------------------------------------------------------------- the rule variant: an index for the predicate

INDEX_ON = re.compile(r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?(?:[`\"\w.]+\s+)?ON\s+(?:ONLY\s+)?([`\"\w.]+)"
                      r"\s*(?:USING\s+\w+\s*)?\(([^;]*?)\)(?:\s*(?:INCLUDE|WHERE|WITH|;|$))", re.I | re.S)
PK_INLINE = re.compile(r"^\s*[`\"]?(\w+)[`\"]?\s+[^,]*?\bPRIMARY\s+KEY\b", re.I | re.M)
PK_TABLE = re.compile(r"\bPRIMARY\s+KEY\s*\(([^)]*)\)", re.I)
UNIQUE_TABLE = re.compile(r"\bUNIQUE\s*(?:NULLS\s+(?:NOT\s+)?DISTINCT\s*)?\(([^)]*)\)", re.I)
UNIQUE_INLINE = re.compile(r"^\s*[`\"]?(\w+)[`\"]?\s+[^,\n]*?\bUNIQUE\b", re.I | re.M)


def _cols(text: str) -> list[str]:
    out = []
    for part in re.split(r"\s*,\s*", text or ""):
        p = part.strip()
        m = re.match(r'^[`"]?(\w+)[`"]?(?:\s+(?:ASC|DESC|NULLS\s+\w+|\w+_ops))*\s*$', p, re.I)
        out.append(m.group(1).lower() if m else "expr:" + p)
    return out


def index_keys(definition: dict | None, extra: list[str] | None = None) -> list[list[str]]:
    """Every index key of a table's definition (CREATE INDEX statements, PRIMARY KEY and UNIQUE), as column lists."""
    if not definition:
        return []
    text = (definition.get("create_sql") or "") + ";\n" + ";\n".join(extra or [])
    name = bare(definition.get("name") or "")
    keys = []
    for m in INDEX_ON.finditer(text):
        if bare(m.group(1)) == name:
            keys.append(_cols(m.group(2)))
    for m in PK_TABLE.finditer(text):
        keys.append(_cols(m.group(1)))
    for m in UNIQUE_TABLE.finditer(text):
        keys.append(_cols(m.group(1)))
    for c in _inline_keys(definition):
        keys.append([c])
    for c in definition.get("unique_columns") or []:
        keys.append([str(c).lower()])
    return keys


def _inline_keys(definition: dict) -> list[str]:
    """Columns declared PRIMARY KEY or UNIQUE in their own column definition."""
    from .rank import _columns
    got = _columns(definition.get("create_sql") or "", definition.get("name") or "")
    out = []
    for col, text in (got[1] if got else {}).items():
        if re.search(r"\bPRIMARY\s+KEY\b|\bUNIQUE\b", text, re.I):
            out.append(col.strip('"`').lower())
    return out


UNIQUE_INDEX = re.compile(r"CREATE\s+UNIQUE\s+INDEX[^;]*?\(([^;]*?)\)\s*(?:WHERE\b([^;]*))?", re.I)


def _keys_every_row(m: re.Match) -> bool:
    """A unique index that keys every row a write gives values to: a full one, or one whose predicate only asks its
    own columns to be set (`WHERE stage IS NOT NULL`, the optional-unique idiom): a row copied there repeats its key."""
    if m.group(2) is None:
        return True
    cols = set(_cols(m.group(1)))
    conds = [c.strip().strip("()").strip() for c in re.split(r"\bAND\b", m.group(2).strip(), flags=re.I)]
    return all((mm := re.fullmatch(r'"?(\w+)"?\s+IS\s+NOT\s+NULL', c, re.I)) and mm.group(1).lower() in cols for c in conds)


def unique_columns(definition: dict | None) -> set[str]:
    """Columns that hold one value per row: a one-column primary key or unique key (a value written there must be new)."""
    if not definition:
        return set()
    text = definition.get("create_sql") or ""
    out = set(_inline_keys(definition))
    for m in list(PK_TABLE.finditer(text)) + list(UNIQUE_TABLE.finditer(text)):
        out.update(_cols(m.group(1)))
    for m in UNIQUE_INDEX.finditer(text):
        if _keys_every_row(m):      # a partial unique index keys only the rows of its predicate (a boolean flag set on one row)
            out.update(c for c in _cols(m.group(1)) if not c.startswith("expr:"))
    out.update(str(c).lower() for c in definition.get("unique_columns") or [])
    return {c for c in out if not c.startswith("expr:")}


def unique_keys(definition: dict | None) -> list[list[str]]:
    """Each primary or unique key as its columns (unique_columns flattens them): a row is one row only when every column
    of one key is given. A partial unique index keys only the rows of its predicate: left out."""
    if not definition:
        return []
    text = definition.get("create_sql") or ""
    keys = [[c] for c in _inline_keys(definition)] + [[str(c).lower()] for c in definition.get("unique_columns") or []]
    keys += [_cols(m.group(1)) for m in list(PK_TABLE.finditer(text)) + list(UNIQUE_TABLE.finditer(text))]
    for m in UNIQUE_INDEX.finditer(text):
        if _keys_every_row(m):
            keys.append(_cols(m.group(1)))
    return [k for k in keys if k and not any(c.startswith("expr:") for c in k)]


def served(key: list[str], keys: list[list[str]]) -> bool:
    """An index whose leading column is one of the predicate's equality columns (or its range column) serves it."""
    if not key:
        return True
    lead = {k for k in key}
    return any(k and k[0] in lead for k in keys)


def index_variant(info: dict, definition: dict | None, engine: str, sql: str) -> dict | None:
    """The rule variant of an UPDATE / DELETE whose predicate no index of the table serves: an index on its equality
    columns (IN columns next, then one range column). None when an index already starts with one of them, or the
    predicate names no column of the table."""
    if info.get("kind") not in ("update", "delete") or engine not in ("postgres", "sqlite") or not definition:
        return None
    eq = list(dict.fromkeys(c.lower() for c in info["key"]["eq"]))
    ins = [c.lower() for c in info["key"]["in"] if c.lower() not in eq]
    rng = [c.lower() for c in info["key"]["range"] if c.lower() not in eq and c.lower() not in ins][:1]
    key = eq + ins + rng
    if not key:
        return None
    if served(key, index_keys(definition)):
        return None
    t = definition["name"]
    name = re.sub(r"_+", "_", f"codecop_w_{bare(t)}_{'_'.join(key)}").lower()[:55] + "_idx"
    q = (lambda n: ".".join('"' + p.replace('"', '""') + '"' for p in n.split("."))) if engine == "postgres" else (lambda n: '"' + n + '"')
    ddl = f"CREATE INDEX {name} ON {q(t) if engine == 'postgres' else q(bare(t))} ({', '.join(q(c) if engine == 'postgres' else q(c) for c in key)})"
    return {"kind": "index", "sql": sql, "setup_sql": [ddl], "same_results": True, "rule": "write_no_usable_index",
            "change": f"Index on {bare(t)} ({', '.join(key)}): the {info['kind'].upper()}'s predicate has no index to start from",
            "tradeoffs": ["extra_storage", "slower_inserts"]}


# ---------------------------------------------------------------------------- candidates

def _roles_left_out(cfg: dict) -> set[str]:
    return {r.strip() for r in str(cfg.get("roles") or "").split(",") if r.strip()}


def is_write(site: dict) -> bool:
    return (site.get("statement") or "") in STATEMENTS


def _origin(site: dict) -> dict:
    return {"role": site.get("role") or "unknown", "kind": ((site.get("origins") or [{}])[0]).get("kind", "unknown"),
            "entry_points": [{k: o.get(k) for k in ("kind", "name", "file", "line")} for o in (site.get("origins") or [])[:3]],
            "path": [], "frequency": {"trigger": "unknown", "every_seconds": 0, "in_loop": bool(site.get("in_loop")), "cache_seconds": 0, "note": ""},
            "verified": False}


def _title(info: dict) -> str:
    kind = info.get("kind") or "write"
    t = bare(info.get("target") or "")
    words = {"insert_values": f"INSERT into {t}", "insert_multi": f"Multi-row INSERT into {t}", "insert_select": f"INSERT ... SELECT into {t}",
             "upsert": f"Upsert into {t}", "update": f"UPDATE of {t}", "delete": f"DELETE from {t}", "ch_mutation": f"Mutation of {t}"}
    out = words.get(kind, f"Write to {t}")
    key = info.get("key") or {}
    by = key.get("eq") or key.get("in") or key.get("range")
    if by and kind in ("update", "delete"):
        out += f" by {', '.join(dict.fromkeys(by))}"
    elif kind in ("update", "delete") and not info.get("where"):
        out += " (every row)"
    return out


def candidate(site: dict, sql: str, info: dict, finding: str, engine: str, definitions: dict[str, dict], notes: list[str],
              cfg: dict) -> dict:
    target_def = definitions.get(bare(info["target"]))
    if info["kind"] in ("insert_values", "insert_multi", "upsert") and target_def and any(s.get("role") == "other" for s in info["slots"].values()):
        # INSERT INTO t VALUES (...) with no column list: the values go to the table's columns in order
        from .rank import _columns
        got = _columns(target_def.get("create_sql") or "", target_def.get("name") or "")
        order = [c.strip('"`') for c in (got[1] if got else {})]
        tree = parse(sql, engine)
        vals = tree.find(exp.Values) if tree is not None else None
        if order and vals is not None and not isinstance(tree.this, exp.Schema):
            for row in vals.expressions:
                for i, v in enumerate(getattr(row, "expressions", []) or []):
                    s = _slot_of(v)
                    if s and i < len(order) and info["slots"].get(s, {}).get("role") == "other":
                        info["slots"][s] = {"role": "insert", "table": info["target"], "column": order[i]}
    variants = []
    from .rank import site_role
    one_off = (site.get("role") or "") in ONE_OFF_ROLES or site_role(site) in ONE_OFF_ROLES
    title = _title(info)
    if site.get("library_trace"):
        title = "Representative " + (_title({**info, "kind": "upsert"}) if site.get("insert_before_update") else title)
        notes = notes + ["Representative library call using a synthetic row. Optional fields and batch sizes can vary."]
        if site.get("insert_before_update"):
            notes.append("An INSERT OR IGNORE and UPDATE run together against an existing key.")
    if cfg["index_rule"] and not one_off and not site.get("insert_before_update"):
        v = index_variant(info, target_def, engine, sql)
        if v:
            variants.append(v)
    tables = [definitions[bare(t)]["name"] for t in info["tables"] if bare(t) in definitions]
    return {
        "finding": finding, "id": site.get("id"), "title": title, "severity": "medium", "confidence": "high",
        "baseline_sql": sql, "params": {}, "tables": tables, "variants": variants, "causes": [],
        "assumptions": ["the code's own write, made runnable by rule: run inside a transaction that is rolled back (on ClickHouse, on an "
                        "empty or copied table), values taken from the sandbox's rows"] + notes,
        "origin": _origin(site),
        "site": {**{k: site.get(k) for k in ("file", "line", "symbol", "sink", "resolution", "flags", "sql_hash")},
                 "same_sql_sites": 1, "score": 0.0, "role": site.get("role") or "unknown", "origins": site.get("origins") or [],
                 "origin_count": site.get("origin_count", 0)},
        "original_sql": site.get("sql") or sql, "sql_from": "code", "located": "site", "built_for": "write",
        **({"library_trace": site["library_trace"]} if site.get("library_trace") else {}),
        "write": {**({"insert_before_update": site["insert_before_update"]} if site.get("insert_before_update") else {}),
                  "kind": info["kind"], "statement": site.get("statement"), "target": target_def["name"] if target_def else info["target"],
                  "slots": info["slots"], "returning": info["returning"], "conflict": info.get("conflict") or [],
                  "conflict_action": info.get("conflict_action"), "key": info["key"], "set_columns": info.get("set_columns") or [],
                  "where": info.get("where") or "", "in_loop": bool(site.get("in_loop")), "role": site.get("role") or "",
                  **({"probe_sql": info["probe_sql"]} if info.get("probe_sql") else {}),
                  **({"row_conditions": info["row_conditions"]} if info.get("row_conditions") else {}),
                  "unique": sorted(unique_columns(target_def)),
                  "settings": {k: cfg[k] for k in ("limit_value", "probe_rows", "array_items")},
                  **({"mutation": info["mutation"]} if info.get("mutation") else {})},
    }


def plan(inventory: dict, engine: str, definition_of, settings: dict | None = None, covered: set[str] | None = None,
         heat: dict[str, float] | None = None) -> tuple[list[dict], dict]:
    """(candidates, writes doc) for every write call site of `inventory`. `definition_of(table) -> definition | None`
    (the run's loaded definitions first, then the pulled catalog, then the repository's schema). `heat`: site id ->
    measured weight (production executions), ordering the candidates when there are more than max_candidates."""
    from . import engines
    cfg = settings_of(settings)
    left_out = _roles_left_out(cfg)
    sites = [s for s in (inventory or {}).get("call_sites") or [] if is_write(s) and not s.get("is_test") and s.get("role") != "test"]
    heat = heat or {}
    sites.sort(key=lambda s: (-float(heat.get(s.get("id"), 0)), -int(s.get("origin_count") or 0), s.get("file") or "", int(s.get("line") or 0)))
    rows, cands = [], []
    by_hash: dict[str, str] = {}
    defs: dict[str, dict] = {}
    # the hottest sites with several evaluated shapes measure more than their first (heat, then entry points: the order above)
    hot = [str(s.get("id")) for s in sites if len(s.get("evaluated") or []) > 1][: int(cfg["shape_sites"])]
    for s in sites:
        row = {"site_id": s.get("id"), "file": s.get("file"), "line": s.get("line"), "statement": s.get("statement"),
               "engine": s.get("engine") or "", "role": s.get("role") or "", "sql_hash": s.get("sql_hash"), "in_loop": bool(s.get("in_loop"))}
        rows.append(row)
        e = s.get("engine") or ""
        if e and e != engine:
            row["reason"] = "write_engine_not_benchmarkable" if e not in engines.supported() else "write_other_engine"
            continue
        from .rank import site_role
        if (s.get("role") or "") in left_out or site_role(s) in left_out:
            row["reason"] = "write_role_left_out"
            continue
        h = s.get("sql_hash")
        if h and h in by_hash:
            row["finding"] = by_hash[h]
            row["reason"] = "write_same_as_another"
            continue
        if covered and str(s.get("id")) in covered:
            continue
        sql, notes, why = write_text(s, engine, cfg)
        if sql is None and s.get("evaluated"):
            sql, notes, why = _evaluated_text(s, engine, cfg, why)
        if sql is None and s.get("agent_write_sql"):
            # no text by rule: the paid step wrote the per-item statement (loops.json agent_statements); run as written
            sql, notes = s["agent_write_sql"], ["the agent's per-item statement (sql_from agent): measured as written"]
            row["sql_from"] = "agent"
        if sql is None:
            row["reason"] = why
            continue
        info = analyse(sql, engine)
        if info is None or not info.get("target"):
            row["reason"] = "write_does_not_parse"
            continue
        row["kind"] = info["kind"]
        missing = []
        for t in info["tables"]:
            if bare(t) in defs:
                continue
            d = definition_of(t)
            if d is None:
                missing.append(t)
            else:
                defs[bare(t)] = d
        if bare(info["target"]) not in defs or missing:
            row["reason"] = "write_table_not_defined"
            row["tables_missing"] = missing[:6] or [info["target"]]
            continue
        if len(cands) >= int(cfg["max_candidates"]):
            row["reason"] = "write_over_max"
            continue
        finding = f"W-{len(cands) + 1:03d}"
        cands.append(candidate(s, sql, info, finding, engine, defs, notes, cfg))
        row["finding"] = finding
        if h:
            by_hash[h] = finding
        if row.get("sql_from") != "agent" and s.get("evaluated") and (s.get("sql") or "") and write_text(s, engine, cfg)[0] is None:
            shapes = _evaluated_texts(s, engine, cfg)
            row["shapes"] = {"found": len(shapes), "measured": [shapes[0][2]] if shapes else []}
            if str(s.get("id")) in hot:
                for sql2, notes2, cond in shapes[1: int(cfg["shapes_per_site"])]:
                    info2 = analyse(sql2, engine)
                    if info2 is None or not info2.get("target") or len(cands) >= int(cfg["max_candidates"]) or \
                            any(bare(x) not in defs for x in info2["tables"]):
                        continue
                    f2 = f"W-{len(cands) + 1:03d}"
                    cands.append(candidate(s, sql2, info2, f2, engine, defs, notes2, cfg))
                    row["shapes"]["measured"].append(cond)
                    row.setdefault("shape_findings", []).append(f2)
            if len(row["shapes"]["measured"]) < len(shapes):
                row["shapes"]["left"] = "not measured: built at run time, low heat" if str(s.get("id")) not in hot else \
                    f"over [writes] shapes_per_site ({cfg['shapes_per_site']})"
    why = Counter(r["reason"] for r in rows if r.get("reason") and r["reason"] != "write_same_as_another")
    doc = {"schema_version": SCHEMA_VERSION, "generated_at": now(), "engine": engine, "settings": cfg, "sites": rows,
           "summary": {"write_sites": len(rows), "candidates": len(cands), "sites_with_candidate": sum(1 for r in rows if r.get("finding")),
                       "by_kind": dict(Counter(c["write"]["kind"] for c in cands).most_common()),
                       "not_built": dict(why.most_common()),
                       "index_variants": sum(1 for c in cands for v in c["variants"] if v.get("rule") == "write_no_usable_index")},
           "definitions": {k: {"name": d["name"], "source": d.get("source") or ("real catalog" if d.get("rows") else "repository")} for k, d in defs.items()}}
    return cands, doc


# ---------------------------------------------------------------------------- the outcome of a benchmarked write

def is_write_candidate(cand: dict) -> bool:
    return isinstance(cand.get("write"), dict)


def outcome(engine: str, cand: dict, record: dict | None, variants: list[dict], settings: dict, floors: tuple[int, int] = (0, 0),
            benched: bool = True, definitions: dict | None = None) -> dict:
    """The outcome below, then the read side's inferred-definition gate (blockers.DEFINITION_INFERRED): an index or a "no
    fix yet" on a target table whose definition was assembled from the statements (usageschema.py) rests on a guessed
    key, so it is not judged. `definitions`: short table name -> definition (blockers' `definitions`)."""
    out = _outcome(engine, cand, record, variants, settings, floors, benched)
    from . import blockers as B
    target = (cand.get("write") or {}).get("target") or ""
    d = (definitions or {}).get(B.short(target)) if target else None
    if d and d.get("from_usage") and (out.get("state") == "fixed" or out.get("reason") in B.NO_FIX_YET
                                      or out.get("reason") in ("fix_costs_inserts", "insert_cost_near_limit", "insert_cost_not_measured")):
        return B.outcome("not_judged", B.DEFINITION_INFERRED, "sandbox",
                         {**(out.get("evidence") or {}), "inferred_tables": [target], "next_step": "add_the_table_definition",
                          "was": out.get("reason")})
    return out


def _outcome(engine: str, cand: dict, record: dict | None, variants: list[dict], settings: dict, floors: tuple[int, int] = (0, 0),
             benched: bool = True) -> dict:
    """The outcome of one benchmarked write (blockers' vocabulary: fixed / blocked / nothing_to_gain / not_judged).

      no record                          bench_not_run
      a table not built, baseline failed sandbox_table_not_loaded / sandbox_could_not_run (with the error's class)
      touched no row, read none          write_touches_no_rows (its WHERE matched nothing on the sandbox's rows)
      a variant with the same final state and fewer pages: as any read (insert side measured: fixed, else the trade-off)
      a variant whose final state differs write_state_differs (blocked)
      at the floor                       nothing_to_gain / write_at_floor: the rows it scans are the rows it changes (+ floor),
                                         or it scans none (an INSERT ... VALUES)
      else                               blocked: no_variant_reads_less / no_variant_proposed (measured; the next step is
                                         a rewrite only an agent can propose)"""
    from . import blockers as B
    if not benched or record is None:
        return B.outcome("not_judged", "bench_not_run", "run")
    nb = record.get("not_benchmarked")
    if nb:
        return B.outcome("not_judged", "sandbox_table_not_loaded" if nb.get("reason") != "definition_incomplete" else "definition_incomplete", "sandbox",
                         {"tables": [{"table": t.get("table"), "error_class": B.error_class(t.get("error"), engine)} for t in nb.get("tables") or []],
                          "detail": (nb.get("detail") or "")[:300]})
    base = record.get("baseline") or {}
    w = base.get("write") or {}
    if not base.get("ok"):
        return B.outcome("not_judged", "sandbox_could_not_run", "sandbox",
                         {"stage": w.get("stage") or "baseline", "error_class": B.error_class(base.get("error"), engine),
                          "error": (base.get("error") or "")[:300]})
    measured = {"read_rows": int(base.get("read_rows") or 0), "read_bytes": int(base.get("read_bytes") or 0),
                "affected_rows": int(w.get("affected_rows") or 0), "wal_bytes": w.get("wal_bytes"), "written_bytes": w.get("written_bytes"),
                "duration_ms": base.get("duration_ms"), "kind": (cand.get("write") or {}).get("kind")}
    kind = measured["kind"]
    if measured["affected_rows"] == 0 and kind in ("update", "delete", "ch_mutation", "insert_select") and w.get("predicate_params"):
        return B.outcome("not_judged", "write_touches_no_rows", "sandbox", {**measured, "next_step": NEXT_STEP["write_touches_no_rows"],
                                                                             "tried": w.get("tried")})
    differ = [v for v in variants if v.get("results_match") is False]
    wins = [v for v in variants if v.get("verdict") == "win"]
    if wins:
        ok, costly, unmeasured = B.insert_cost_rule(wins, settings, engine)
        if ok:
            best = B._best(ok, measured)
            return B.outcome("fixed", "verified", "sandbox", {**measured, "kind": best["kind"], "write_kind": kind, **B._ratios(best, measured),
                                                              **B._insert_evidence(best), "same_final_state": True})
        if costly:
            best = B._best(costly, measured)
            near = bool((best.get("insert_cost") or {}).get("near_limit"))
            return B.outcome("blocked", "insert_cost_near_limit" if near else "fix_costs_inserts", "sandbox",
                             {**measured, "kind": best["kind"], **B._ratios(best, measured), **B._insert_evidence(best), "trade_off": True},
                             [{"code": "no_fix_found", "table": None, "read": {"read_rows": measured["read_rows"]}, "from": "computed", "removed_by": []}])
        best = B._best(unmeasured, measured)
        return B.outcome("not_judged", "insert_cost_not_measured", "sandbox", {**measured, "kind": best["kind"], **B._ratios(best, measured),
                                                                               **B._insert_evidence(best)})
    if differ:
        v = differ[0]
        return B.outcome("blocked", "write_state_differs", "sandbox", {**measured, "kind": v.get("kind"), "compared": v.get("compared") or ""},
                         [{"code": "no_fix_found", "table": None, "read": {"read_rows": measured["read_rows"]}, "from": "computed", "removed_by": []}])
    floor_rows = int(settings.get("write_floor_rows") or DEFAULTS["floor_rows"])
    scanned_beyond = max(measured["read_rows"] - measured["affected_rows"], 0)
    if measured["read_rows"] == 0 or scanned_beyond <= floor_rows:
        how = ("it reads no table rows: one statement writes its rows" if measured["read_rows"] == 0 else
               f"it scans {measured['read_rows']:,} rows to change {measured['affected_rows']:,}")
        return B.outcome("nothing_to_gain", "write_at_floor", "sandbox", {**measured, "floor_rows": floor_rows, "how": how,
                                                                           "scans": [s.get("node") for s in base.get("scans") or []][:6]})
    if (cand.get("write") or {}).get("role") in ONE_OFF_ROLES:
        # a migration's or a script's write runs once: what it costs is measured, and no index or rewrite pays that back
        return B.outcome("nothing_to_gain", "write_runs_once", "sandbox", {**measured, "role": cand["write"]["role"],
                                                                            "scanned_beyond_changed": scanned_beyond})
    measured_variants = [v for v in variants if v.get("verdict") not in ("failed", "untested")]
    if variants and not measured_variants:
        failed = [v for v in variants if v.get("verdict") == "failed"]
        return B.outcome("not_judged", "sandbox_could_not_run", "sandbox",
                         {**measured, "stage": "variant", "error_classes": sorted({B.error_class(B._variant_error(v), engine) for v in failed})})
    blockers = [{"code": "no_fix_found", "table": bare((cand.get("write") or {}).get("target") or ""), "read": {"read_rows": measured["read_rows"],
                 "affected_rows": measured["affected_rows"]}, "from": "computed", "removed_by": ["index", "query"]}]
    if not variants:
        return B.outcome("blocked", "no_variant_proposed", "sandbox", {**measured, "scanned_beyond_changed": scanned_beyond}, blockers)
    best = B._best(measured_variants, measured)
    return B.outcome("blocked", "no_variant_reads_less", "sandbox", {**measured, "kind": best["kind"], **B._ratios(best, measured)}, blockers)


# ---------------------------------------------------------------------------- the rank and profile with the writes

def extend(rank: dict | None, profile: dict | None, inventory: dict, engine: str, facts=None, settings: dict | None = None,
           schema_settings: dict | None = None, previous: dict | None = None,
           baseline_settings: dict | None = None) -> tuple[dict, dict | None, dict]:
    """rank and profile with the write candidates: each write table's definition (the run's own; else the pulled
    catalog's; else the repository's schema, `schema only`) and a profile for every table the profile does not describe.
    Copies; the files on disk are not changed. Returns (rank, profile, writes doc)."""
    from . import loopschema
    cfg = settings_of(settings)
    rank = copy.deepcopy(rank) if rank else {"engine": engine, "engine_version": "", "candidates": [], "table_definitions": [],
                                              "agent": {"runner": "", "model": "", "cost_usd": 0.0}, "shortlist": [], "rejected": []}
    if not cfg["build"]:
        return rank, profile, {"schema_version": SCHEMA_VERSION, "engine": engine, "sites": [], "summary": {"off": True}}
    if engine == "mongodb":     # a command as JSON: measured as a loop's per-item write (loopmongo.py), not alone
        from . import loopmongo
        return rank, profile, loopmongo.writes_doc(inventory, cfg, _roles_left_out(cfg))
    loaded = {bare(d["name"]): d for d in rank.get("table_definitions") or []}
    added: dict[str, dict] = {}

    rekeyed: dict[str, dict] = {}

    def keyed(d: dict) -> dict:
        """A PostgreSQL table written from the repository's schema, with the keys its migrations declare (see _keyed)."""
        if engine != "postgres" or d.get("source") != "repository":
            return d
        return _keyed(d, inventory)

    def definition_of(t: str) -> dict | None:
        b = bare(t)
        if b in loaded:
            d = keyed(loaded[b])
            if d is not loaded[b]:
                loaded[b] = rekeyed[b] = d
            return d
        if b in added:
            return added[b]
        d = None
        if facts is not None:
            try:
                d = facts.definition(engine, t) or facts.definition(engine, b)
            except Exception:       # noqa: BLE001 - a catalog that cannot give it is the same as no catalog entry
                d = None
        if d is None:
            if engine == "sqlite":
                from . import baseline
                d = baseline.definition_of(t, engine, inventory, None, loaded, [], baseline_settings or {})
            else:
                d = loopschema.definition(inventory, re.sub(r'[`"]', "", t), engine)
            if d is not None:
                d = keyed(d)
        if d is not None:
            added[b] = d
        return d
    heat = _site_heat(facts, engine)
    cands, doc = plan(inventory, engine, definition_of, cfg, heat=heat)
    keep_names(cands, doc, previous)
    used = {bare(t) for c in cands for t in c["tables"]}
    added = {k: v for k, v in added.items() if k in used}
    if not cands:
        return rank, profile, doc
    rank["candidates"] = [c for c in rank.get("candidates") or [] if not is_write_candidate(c)] + cands
    rank["table_definitions"] = [rekeyed.get(bare(d["name"]), d) for d in rank.get("table_definitions") or []] + [added[t] for t in sorted(added)]
    prof = copy.deepcopy(profile) if profile else {"engine": engine, "tables": []}
    for t in prof.get("tables") or []:
        d = rekeyed.get(bare(t.get("name") or ""))
        for c in t.get("columns") or [] if d else []:
            if str(c.get("name") or "").lower() in {u.lower() for u in d.get("unique_columns") or []}:
                c["kind"] = "unique"      # the key it now has: one value per row
    have = {bare(t["name"]) for t in prof.get("tables") or []}
    real = {}
    if facts is not None:
        try:
            real = {bare(k): v for k, v in (facts.tables(engine) or {}).items()}
        except Exception:       # noqa: BLE001
            real = {}
    scfg = loopschema.settings_of(schema_settings)
    for t in sorted(added):
        if t in have:
            continue
        d = added[t]
        if d.get("source") == "real catalog" and t in real and facts is not None:
            got = _catalog_table_profile(d, real[t], cands, facts, engine)
            if got is not None:
                prof.setdefault("tables", []).append(got)
                continue
        prof.setdefault("tables", []).append(loopschema.schema_profile(d, inventory, engine, scfg))
    doc["tables_added"] = sorted(added)
    return rank, prof, doc


def _make_key(sql: str, col: str) -> tuple[str, int]:
    """`col` made the table's primary key, with the default such a key has in a migration (a uuid generated, an integer
    from an identity), so an INSERT that leaves it to the database still runs."""
    def one(m: re.Match) -> str:
        typ = m.group(2).strip().lower()
        default = " DEFAULT gen_random_uuid()" if typ == "uuid" else (" GENERATED BY DEFAULT AS IDENTITY" if typ in ("integer", "bigint", "smallint") else "")
        return f"{m.group(1)}{m.group(2)}{default} PRIMARY KEY{m.group(3)}"
    return re.subn(rf'("{re.escape(col)}"\s+)([\w ]+?)(,|\n\))', one, sql, count=1)


def _keyed(d: dict, inventory: dict) -> dict:
    """discover keeps a migration's columns, not its keys: the keys and indexes the DDL declares (_with_ddl_keys), and,
    with still no primary key, `id` as the key (rows generated unique on it), as such tables have. Without it every
    `WHERE id = $1` scans the sandbox's table and an index on id looks like a fix production already has."""
    if "Keys and indexes from the migrations" in (d.get("basis") or "") or "taken as the primary key" in (d.get("basis") or ""):
        return d
    out = _with_ddl_keys(d, inventory)
    if "PRIMARY KEY" not in (out.get("create_sql") or "").upper():
        sql2, n = _make_key(out.get("create_sql") or "", "id")
        if n:
            out = {**out, "create_sql": sql2, "unique_columns": sorted(set(out.get("unique_columns") or []) | {"id"}),
                   "basis": (out.get("basis") or "") + " Its `id` column is taken as the primary key (the schema read gave no key)."}
    return out


def _with_ddl_keys(d: dict, inventory: dict) -> dict:
    """A table written from the repository's schema (discover keeps columns, not keys) with the keys and indexes its
    migrations declare: the DDL call sites' CREATE TABLE (a PRIMARY KEY, UNIQUE) and CREATE [UNIQUE] INDEX ... ON it.
    A one-column primary key is made the column's own (rows generated unique on it); every other key becomes an index."""
    name = bare(d.get("name") or "")
    pk: list[str] = []
    keys: list[list[str]] = []
    for s in (inventory or {}).get("call_sites") or []:
        if s.get("statement") != "ddl" or name not in (s.get("sql") or "").lower():
            continue
        text = s.get("sql") or ""
        for m in re.finditer(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([`\"\w.]+)\s*\(", text, re.I):
            if bare(m.group(1)) != name:
                continue
            depth, i = 1, m.end()
            while i < len(text) and depth:
                depth += {"(": 1, ")": -1}.get(text[i], 0)
                i += 1
            body = text[m.end():i - 1]
            for mm in PK_TABLE.finditer(body):
                pk = [c for c in _cols(mm.group(1)) if not c.startswith("expr:")]
            for mm in re.finditer(r'^\s*"?(\w+)"?\s+[^,\n]*?\bPRIMARY\s+KEY\b', body, re.I | re.M):
                pk = [mm.group(1).lower()]
            for mm in UNIQUE_TABLE.finditer(body):
                keys.append([c for c in _cols(mm.group(1)) if not c.startswith("expr:")])
            for mm in re.finditer(r'^\s*"?(\w+)"?\s+[^,\n]*?\bUNIQUE\b', body, re.I | re.M):
                keys.append([mm.group(1).lower()])
        for m in INDEX_ON.finditer(text):
            if bare(m.group(1)) == name:
                keys.append([c for c in _cols(m.group(2)) if not c.startswith("expr:")])
    if not pk and not keys:
        return d
    sql = d.get("create_sql") or ""
    cols = set(re.findall(r'^\s*"(\w+)"\s', sql, re.M))
    lower = {c.lower(): c for c in cols}
    if len(pk) == 1 and pk[0] in lower and "PRIMARY KEY" not in sql.upper():
        sql, _ = _make_key(sql, lower[pk[0]])
    elif len(pk) > 1:
        keys.insert(0, pk)
    have = {tuple(k) for k in index_keys({**d, "create_sql": sql})}
    target = sql.split("CREATE TABLE", 1)[1].split("(", 1)[0].strip() if "CREATE TABLE" in sql else d["name"]
    for k in keys:
        if k and all(c in lower for c in k) and tuple(k) not in have:
            have.add(tuple(k))
            sql += f";\nCREATE INDEX ON {target} ({', '.join(chr(34) + lower[c] + chr(34) for c in k)})"
    return {**d, "create_sql": sql, "unique_columns": sorted(set(d.get("unique_columns") or []) | ({pk[0]} if len(pk) == 1 else set())),
            "basis": (d.get("basis") or "") + " Keys and indexes from the migrations' DDL."}


def _catalog_table_profile(d: dict, t: dict, cands: list[dict], facts, engine: str) -> dict | None:
    """A profile of a catalog table from the catalog alone: its real row count and every column a write names."""
    from . import catalog_profile as CP, profile as profile_mod
    cols = t.get("columns") or []
    if not cols:
        return None
    sqls = " ".join(c["baseline_sql"] for c in cands if bare(d["name"]) in {bare(x) for x in c["tables"]})
    rows = int(t.get("rows") or 0)
    table = {"name": d["name"], "rows": rows, "rows_basis": "real catalog", "rows_confidence": "high", "basis": "catalog, no agent",
             "columns": [], "fixtures": [], "relations": []}
    used = CP._used_columns(sqls, cols, [])
    for c in used:
        table["columns"].append(CP.column_spec(c, rows, sorting=[], days_back=CP._days_back(t), literals=None))
    try:
        profile_mod.apply_facts(table, engine, facts)
    except Exception:       # noqa: BLE001
        pass
    return table


def _site_heat(facts, engine: str) -> dict[str, float]:
    """site id -> production executions of the shapes located to it (ordering only)."""
    out: dict[str, float] = {}
    if facts is None:
        return out
    try:
        m = facts.match(engine) or {}
    except Exception:       # noqa: BLE001
        return out
    for q in m.get("queries") or []:
        for sid in q.get("site_ids") or []:
            out[sid] = out.get(sid, 0.0) + float(q.get("executions") or 0)
    return out


def load(out_dir) -> dict | None:
    import json
    from pathlib import Path
    p = Path(out_dir) / FILE
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return None


def with_outcomes(doc: dict, findings: list[dict]) -> dict:
    """writes.json's sites with the outcome of their candidate (findings.json), and the roll-up: write sites by state,
    the not-built ones by reason."""
    by_finding = {f.get("finding"): f.get("outcome") or {} for f in findings or [] if str(f.get("finding") or "").startswith("W-")}
    states: Counter = Counter()
    reasons: Counter = Counter()
    for r in doc.get("sites") or []:
        o = by_finding.get(r.get("finding")) if r.get("finding") else None
        if o:
            r["outcome"] = {k: o.get(k) for k in ("state", "reason", "from")}
            states[o.get("state")] += 1
            if o.get("state") == "not_judged":
                reasons[o.get("reason")] += 1
        elif r.get("reason"):
            r["outcome"] = {"state": "not_judged", "reason": r["reason"], "next_step": REASONS.get(r["reason"], "none")}
            states["not_judged"] += 1
            reasons[r["reason"]] += 1
    doc.setdefault("summary", {})["states"] = dict(states)
    doc["summary"]["not_judged_reasons"] = dict(reasons.most_common())
    return doc


def name_key(cand: dict) -> str:
    """What a write finding stands for across passes: its call site and its statement's text."""
    prefix = (cand.get("write") or {}).get("insert_before_update") or ""
    return f"{cand.get('id')}|{text_hash(prefix + (cand.get('baseline_sql') or ''))}"


def keep_names(cands: list[dict], doc: dict, previous: dict | None) -> None:
    """Give each write the name (`W-012`) it had in the out dir's last writes.json, so a later pass that builds fewer or
    more writes (a follow-up, another engine's run) does not number the same statement differently: the bench's records
    and the report meet on the name. New statements are numbered after the highest name used before."""
    old = {name_key(c): c["finding"] for c in (previous or {}).get("candidates") or [] if c.get("finding")}
    if not old or not cands:
        return
    taken = set(old.values())
    top = max((int(n[2:]) for n in taken if n[2:].isdigit()), default=0)
    rename: dict[str, str] = {}
    for c in cands:
        want = old.get(name_key(c))
        if want is None or want in rename.values():
            top += 1
            want = f"W-{top:03d}"
        rename[c["finding"]] = want
    for c in cands:
        c["finding"] = rename[c["finding"]]
    for r in doc.get("sites") or []:
        if r.get("finding") in rename:
            r["finding"] = rename[r["finding"]]
        if r.get("shape_findings"):
            r["shape_findings"] = [rename.get(x, x) for x in r["shape_findings"]]


def keep_measured(doc: dict, previous: dict | None, out_dir) -> None:
    """Keep the writes an earlier pass of this out dir built and the bench measured (bench.json holds their record), when
    this pass did not build them (a follow-up with fewer table definitions): writes.json is what the report reads, and a
    measured write must not drop out of it."""
    import json
    from pathlib import Path
    if not previous or previous.get("engine") != doc.get("engine"):
        return
    try:
        bench = json.loads((Path(out_dir) / "bench.json").read_text())
    except (OSError, ValueError):
        return
    measured = {(f.get("finding"), f.get("candidate_id")) for sc in bench.get("scales") or [] for f in sc.get("findings") or []
                if "carried_from" not in f}
    have = {c["finding"] for c in doc.get("candidates") or []}
    kept = [c for c in previous.get("candidates") or [] if c.get("finding") not in have and (c.get("finding"), c.get("id")) in measured]
    if not kept:
        return
    doc["candidates"] = list(doc.get("candidates") or []) + kept
    names = {bare(d["name"]) for d in doc.get("table_definitions") or []}
    used = {bare(t) for c in kept for t in c.get("tables") or []}
    doc["table_definitions"] = list(doc.get("table_definitions") or []) + [
        d for d in previous.get("table_definitions") or [] if bare(d["name"]) in used - names]
    rows = {str(r.get("site_id")): r for r in previous.get("sites") or []}
    ids = {str(c.get("id")) for c in kept}
    doc["sites"] = [rows.get(str(r.get("site_id")), r) if str(r.get("site_id")) in ids else r for r in doc.get("sites") or []]
    doc.setdefault("summary", {})["kept_from_earlier_pass"] = len(kept)


def text_hash(sql: str) -> str:
    return hashlib.sha1(" ".join(sql.split()).encode()).hexdigest()[:12]


def finding_block(cand: dict, record: dict | None) -> dict:
    """findings.json `write` of a write finding (the console and the management API read it as it is)."""
    wd = cand.get("write") or {}
    base = (record or {}).get("baseline") or {}
    m = base.get("write") or {}
    out = {"kind": wd.get("kind"), "statement": wd.get("statement"), "target": wd.get("target"), "returning": bool(wd.get("returning")),
           "conflict": wd.get("conflict") or [], "key": wd.get("key") or {}, "in_loop": bool(wd.get("in_loop")),
           "measured": bool(base.get("ok"))}
    if base.get("ok"):
        out.update({k: m.get(k) for k in ("affected_rows", "wal_bytes", "wal_records", "wal_fpi", "dirtied_blocks", "written_rows",
                                          "written_bytes", "trigger_ms", "copy", "tried") if m.get(k) is not None})
        out["params_used"] = m.get("params_used") or {}
        out["params_how"] = m.get("params_how") or {}
        out["state_compared"] = m.get("state_compared") or ""
        out["rows_scanned"] = int(base.get("read_rows") or 0)
        out["pages"] = int((base.get("read_bytes") or 0) // 8192) if "shared_hit_blocks" in base else base.get("pages")
        out["duration_ms"] = base.get("duration_ms")
    vs = (record or {}).get("variants") or []
    out["variants"] = [{"index": v.get("index"), "kind": v.get("kind"), "rule": v.get("rule"), "verdict": v.get("verdict"),
                        "same_final_state": v.get("same_final_state"), "compared": v.get("compared") or "",
                        "affected_rows": ((v.get("measurement") or {}).get("write") or {}).get("affected_rows"),
                        "wal_bytes": ((v.get("measurement") or {}).get("write") or {}).get("wal_bytes")} for v in vs]
    return out


def merge_bench(previous: dict | None, result: dict) -> dict:
    """bench.json after a `--writes-only` pass: the earlier records kept, every write record (`W-`) replaced by this
    pass's. A pass at fewer scales puts its records on the earlier bench's scale of the same fraction, else its largest."""
    from . import bench as bench_mod
    if not previous or not previous.get("scales"):
        return result
    merged = dict(previous)
    new_scales = result.get("scales") or []
    by_fraction = {round(float(s.get("fraction") or 0), 6): s for s in new_scales}
    old = previous.get("scales") or []
    out = []
    for i, sc in enumerate(old):
        f = round(float(sc.get("fraction") or 0), 6)
        new_sc = by_fraction.get(f)
        if new_sc is None and i == len(old) - 1 and new_scales:
            new_sc = new_scales[-1]
        add = (new_sc or {}).get("findings") or []
        again = {r.get("finding") for r in add}
        # a pass over some writes (`--only W-...`) replaces those; every other record stays as it was
        keep = [r for r in sc.get("findings") or [] if r.get("finding") not in again]
        tables = {t.get("name"): t for t in sc.get("tables") or []}
        for t in (new_sc or {}).get("tables") or []:
            tables.setdefault(t.get("name"), t)
        out.append({**sc, "findings": keep + [r for r in add if str(r.get("finding") or "").startswith("W-")], "tables": list(tables.values())})
    merged["scales"] = out
    merged["outcomes"] = {**(previous.get("outcomes") or {}),
                          **{k: v for k, v in (result.get("outcomes") or {}).items() if k.startswith("W-")}}
    merged["summary"] = bench_mod.summary(merged)
    merged["passes"] = list(previous.get("passes") or [{"generated_at": previous.get("generated_at"), "kind": "bench",
                                                         "duration_s": previous.get("duration_s")}]) + [
        {"generated_at": result.get("generated_at"), "kind": "writes", "duration_s": result.get("duration_s"),
         "statements": sum(1 for s in new_scales[-1:] for _ in s.get("findings") or [])}]
    merged["duration_s"] = round(float(previous.get("duration_s") or 0) + float(result.get("duration_s") or 0), 1)
    return merged


def summary_for_findings(doc: dict) -> dict:
    """findings.json `writes`: the roll-up of every write call site (states, reasons), and the plan's counts."""
    s = doc.get("summary") or {}
    return {"file": FILE, "write_sites": s.get("write_sites", 0), "candidates": s.get("candidates", 0),
            "sites_with_candidate": s.get("sites_with_candidate", 0), "by_kind": s.get("by_kind") or {},
            "states": s.get("states") or {}, "not_judged_reasons": s.get("not_judged_reasons") or {},
            "not_built": s.get("not_built") or {}, "index_variants": s.get("index_variants", 0),
            "ch_tiny_inserts": (doc.get("ch_tiny_inserts") or [])[:50],
            "reasons": {k: {"label": WORDS.get(k, k), "next_step": v} for k, v in REASONS.items()}}


TINY = {"tiny_insert_rows": 1000, "tiny_min_inserts_per_hour": 60}


def ch_tiny_inserts(workload: dict | None, inventory: dict | None, settings: dict | None = None) -> list[dict]:
    """ClickHouse tables production inserts into many times an hour with few rows each (the pull's per-table insert
    statistics, `ch.workload.inserts`): each insert makes at least one part the server merges later. Evidence with
    production counts, never a win: batching on the client or `async_insert` trades insert latency (and, with
    `wait_for_async_insert = 0`, the moment a row is durable) for fewer parts. Not sandbox-verified in this build."""
    cfg = {**TINY, **{k: v for k, v in (settings or {}).items() if k in TINY and isinstance(v, (int, float))}}
    ch = ((workload or {}).get("connections") or {}).get("clickhouse") or {}
    hours = float(ch.get("window_hours") or 0) or None
    rows = ch.get("inserts") or []
    if not rows or not hours:
        return []
    sites: dict[str, list[str]] = {}
    for s in (inventory or {}).get("call_sites") or []:
        if s.get("statement") == "insert" and not s.get("is_test") and (s.get("engine") or "") in ("clickhouse", ""):
            for t in s.get("writes") or s.get("tables") or []:
                sites.setdefault(bare(t), []).append(s.get("id"))
    total_ms = sum(int(r.get("total_ms") or 0) for r in rows) or 1
    out = []
    for r in rows:
        per_hour = int(r.get("inserts") or 0) / hours
        med = int(r.get("median_written_rows") or 0)
        if med >= cfg["tiny_insert_rows"] or per_hour < cfg["tiny_min_inserts_per_hour"]:
            continue
        out.append({"table": r.get("table"), "database": r.get("database"), "inserts": int(r.get("inserts") or 0),
                    "inserts_per_hour": round(per_hour, 1), "median_rows": med, "written_rows": int(r.get("written_rows") or 0),
                    "insert_ms": int(r.get("total_ms") or 0), "share_of_insert_time": round(int(r.get("total_ms") or 0) / total_ms, 4),
                    "window_hours": hours, "site_ids": sites.get(bare(r.get("table") or ""), [])[:10],
                    "change": "batch rows on the client, or async_insert", "trade_off": True, "verified": False,
                    "words": f"{per_hour:,.0f} inserts an hour of about {med:,} rows each: each makes a part the server merges later; "
                             "batching or async_insert trades insert latency for fewer parts (a trade-off, not verified here)"})
    out.sort(key=lambda x: -x["inserts"])
    return out


def _register_reasons() -> None:
    """The unjudged reasons writes add, in the shared vocabulary (coverage_reasons)."""
    try:
        from . import coverage_reasons as R
    except ImportError:         # an older tree without the shared vocabulary
        return
    stage = {"write_other_engine": "runs", "write_engine_not_benchmarkable": "runs", "write_no_statement_text": "obtained",
             "write_has_run_time_parts": "obtained", "write_does_not_parse": "plans", "write_table_not_defined": "plans",
             "write_role_left_out": "runs", "write_over_max": "runs", "write_engine_not_run": "runs"}
    steps = {"scan_with_its_engine": "scan every engine (--engine auto)", "none_codecop_side": "nothing on the repository's side",
             "ask_agent_for_statement": "ask the agent by heat", "pull_its_database": "pull its database",
             "change_writes_roles_setting": "change [writes] roles", "raise_writes_max_candidates": "raise [writes] max_candidates"}
    for code, st in stage.items():
        R.register(code, st, WORDS[code][0].upper() + WORDS[code][1:], steps.get(REASONS[code], REASONS[code]), REASONS[code])
    R.register("write_touches_no_rows", "runs", "Write touches no rows: its WHERE matched no sandbox row", "add fixture rows",
               "add_fixture_rows")
    R.register("write_state_not_compared", "outcome", "Write: final state not compared", "nothing on the repository's side", "none_codecop_side")
    R.register("write_not_replayable", "runs", "Write could not be replayed in the sandbox", "nothing on the repository's side", "none_codecop_side")


_register_reasons()
