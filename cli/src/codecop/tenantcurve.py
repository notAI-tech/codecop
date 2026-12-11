"""A large tenant: the statements that filter on the tenant column, measured while one tenant owns more and more rows.

A statement that is cheap for a typical tenant can be slow for one very large tenant (a key that does not lead with the
tenant, a sort of every row the tenant owns). The bench's data puts a few rows under each statement's own values, so
such a statement looks cheap. This stage finds the tenant column from usage and measures the growth curve itself:

  which column   a column bound by an equality parameter (`col = ?`) in at least `tenant_min_statements` statements on
                 at least `tenant_min_tables` tables, decided from those counts alone (no names). A column generated
                 unique (a row key) is not a tenant. The most used one is picked; the rest are said with their counts.
  which data     at the largest scale, per load group while its tables are loaded: every table of the group with that
                 column gets one more tenant, a value no generated row holds, whose rows are copies of the table's own
                 rows (every other column as generated; a unique column made distinct per copy), grown in steps to each
                 of `tenant_sizes` rows. PostgreSQL is analyzed after each step, so the planner knows the tenant.
  what           every statement of the group with the tenant parameter: its baseline with that parameter set to the
                 large tenant, at each size (the curve); and at the largest size each variant that ran on the typical
                 run, judged as the bench judges (bench.verdict). After the group the added rows are removed (ClickHouse:
                 the new parts dropped; PostgreSQL: deleted and vacuumed), so later groups read the tables as loaded.
  record         `large_tenant` on the statement's bench record: {column, value_kind, curve: [{tenant_rows, read_rows,
                 read_bytes, duration_ms, result_rows}], growth, variants: [{index, verdict, reason, label}]} or
                 {measured: false, why}. The run says which column and the counts (`large_tenant` on bench.json).

What it decides (winrules.large_tenant_label): a variant that is no win on the typical run and a win for the large tenant
is "worth it for large tenants", never a win; a win on the typical run that is slower for the large tenant is mixed.

Settings under `[bench]`: tenant_curve (default true), tenant_min_statements (3), tenant_min_tables (2), tenant_sizes
("10000,100000,1000000"), tenant_max_statements (0: every statement that has the parameter), tenant_variants (true),
tenant_disk_share (0.5: a step is not grown when its rows would take more of the free disk), tenant_max_columns (3: more
than one name of the owner, each on tables the ones before are not on and in at least tenant_extra_min_share (0.15) as
many statements as the first), tenant_max_seconds (900: the stage's time budget in a run,
raised by tenant_seconds_per_statement (3) for every statement bound to the column, so it grows with the work; past it the
statements with no fix to judge are not measured further, counted as `time_budget` with the size they stopped at, while
statements with a fix are always measured; the budget never stops the scan; 0: no budget), tenant_seed (true: the large
tenant's rows are copied from the rows the statements' own owner value holds, so their other filters still match),
tenant_advisor (true: the access-path advisor's indexes measured on a statement are measured again for the large tenant
and labelled as its variants are), tenant_statement_timeout_s (30: the longest one measurement of the stage may run; a
statement over it at a size is said as over the limit there and not measured at larger sizes), tenant_column ("": from
usage; a name: that column is the owner wherever a statement filters on it), tenant_writes (true: UPDATE, DELETE and
INSERT statements whose owner column is a slot are measured as the write bench measures them, in its rolled-back
transaction or on a table copy, with the large tenant's value).
"""

from __future__ import annotations

import math
import re
import time

DEFAULTS = {"tenant_curve": True, "tenant_min_statements": 3, "tenant_min_tables": 2, "tenant_sizes": "10000,100000,1000000",
            "tenant_max_statements": 0, "tenant_variants": True, "tenant_disk_share": 0.5, "tenant_max_columns": 3,
            "tenant_max_seconds": 900, "tenant_seconds_per_statement": 3, "tenant_extra_min_share": 0.15,
            "tenant_seed": True, "tenant_advisor": True,
            "tenant_statement_timeout_s": 30, "tenant_column": "", "tenant_writes": True}
EQ_OPS = ("=", "==")
NOT_TENANT_KINDS = ("unique", "timestamp", "categorical", "constant", "float")
UUID_VALUE = "00000000-0000-4000-8000-0000000c0dec"     # the large tenant's id: a shape no generated row holds
INT_VALUE = 2_000_000_001
SMALL_INT_VALUE = 32_001
NOT_RUN = ("failed", "untested")


def cfg_of(settings: dict | None) -> dict:
    s = settings or {}
    return {k: (s[k] if s.get(k) is not None else v) for k, v in DEFAULTS.items()}


def sizes_of(cfg: dict) -> list[int]:
    raw = cfg.get("tenant_sizes")
    items = raw if isinstance(raw, (list, tuple)) else str(raw or "").split(",")
    out = sorted({int(float(x)) for x in items if str(x).strip() and float(x) > 0})
    return out


def _bare(name: str) -> str:
    return str(name or "").replace('"', "").replace("`", "").split(".")[-1].lower()


def bindings(cand: dict, profile: dict) -> list[tuple[str, str, str]]:
    """(table, column, parameter) for each equality parameter of the statement that a fixture puts on a column.

    The fixtures of the statement hold its parameter values on the column each filters (baseline._fixtures, the agent's
    profile): a parameter whose value a fixture of one of the statement's tables sets is bound to that column."""
    ops = cand.get("param_ops") or {}
    params = {k: v for k, v in (cand.get("params") or {}).items() if not ops or ops.get(k) in EQ_OPS}
    if not params:
        return []
    mine = {_bare(t) for t in cand.get("tables") or []}
    ids = {cand.get("finding")}
    out = []
    for t in (profile or {}).get("tables") or []:
        if _bare(t.get("name")) not in mine:
            continue
        for f in t.get("fixtures") or []:
            if not ids & set(str(f.get("id") or "").split("+")):
                continue
            for v in f.get("values") or []:
                for name, value in params.items():
                    if v.get("column") and value is not None and str(v.get("value")) == str(value):
                        out.append((t["name"], v["column"], name))
    sql = cand.get("baseline_sql") or ""
    out = [b for b in out if _written(sql, b[1], b[2]) is not False]
    # a parameter no fixture holds (the agent's own statements carry literal values): the column the text compares it with
    # (`col = {p}`), on each of the statement's tables; a table that has no such column is dropped once the sandbox says so
    # (measure_findings)
    held = {b[2] for b in out}
    for t in cand.get("tables") or []:
        for name in params:
            if name not in held:
                out += [(t, col, name) for col in _written_columns(sql, name)]
    return sorted(set(out))


def _written_columns(sql: str, param: str) -> set[str]:
    ph = _placeholder(param)
    col = r"(?:[\w\"`]+\.)?[\"`]?(\w+)[\"`]?"
    return {m.group(1) or m.group(2) for m in re.finditer(rf"\b{col}\s*(?:=|==)\s*{ph}|{ph}\s*(?:=|==)\s*{col}\b", sql, re.I)} - {None}


def _placeholder(name: str) -> str:
    n = re.escape(name)
    return rf"(?:\{{{n}:[^}}]+\}}|%\({n}\)s|(?<![:\w]):{n}\b|\${n}\b|@{n}\b)"


def _written(sql: str, column: str, param: str) -> bool | None:
    """Whether the statement compares this column with this parameter (`col = {p:T}`, either side, any alias); None when
    the parameter's placeholder is not found in the text (then the fixture's value alone binds it). Two parameters with
    the same value (both typed `...0001`) are told apart this way."""
    ph = _placeholder(param)
    if not re.search(ph, sql):
        return None
    col = rf"(?:[\w\"`]+\.)?[\"`]?{re.escape(column)}[\"`]?"
    return bool(re.search(rf"\b{col}\s*(?:=|==)\s*{ph}|{ph}\s*(?:=|==)\s*{col}\b", sql, re.I))


def _seeds(todo: list, profile: dict) -> dict[str, tuple]:
    """table -> (the owner value the most statements on it give, the other columns they filter with `=`): what the large
    tenant's rows are copied from, and the columns every copy keeps."""
    from collections import Counter
    vals: dict[str, Counter] = {}
    cols: dict[str, set] = {}
    for c, _, bound in todo:
        params = c.get("params") or {}
        own = {(_bare(t), p) for t, _, p in bound}
        for t, _, p in bound:
            if params.get(p) is not None:
                vals.setdefault(_bare(t), Counter())[str(params[p])] += 1
        for t, col, p in bindings(c, profile):
            if (_bare(t), p) not in own:
                cols.setdefault(_bare(t), set()).add(col)
    return {t: (cnt.most_common(1)[0][0], cols.get(t, set())) for t, cnt in vals.items()}


def _kinds(profile: dict) -> dict[tuple[str, str], str]:
    return {(_bare(t.get("name")), str(c.get("name") or "").lower()): str(c.get("kind") or "")
            for t in (profile or {}).get("tables") or [] for c in t.get("columns") or []}


def choose(candidates: list[dict], profile: dict, cfg: dict) -> dict:
    """The tenant column from usage: {column, statements, tables, others: [...], checked} or {column: None, why, ...}."""
    kinds = _kinds(profile)
    stmts: dict[str, set] = {}
    tables: dict[str, set] = {}
    excluded: dict[str, str] = {}
    other_tables: dict[str, set] = {}       # where the column is a row key, a time, a category: not a tenant there
    checked = 0
    for c in candidates:
        if isinstance(c.get("write"), dict) or str(c.get("finding", "")).endswith("~heavy"):
            continue
        checked += 1
        for table, col, _ in bindings(c, profile):
            key = col.lower()
            kind = kinds.get((_bare(table), key), "")
            if kind in NOT_TENANT_KINDS:
                excluded[key] = f"generated {kind}"
                other_tables.setdefault(key, set()).add(_bare(table))
                continue
            stmts.setdefault(key, set()).add(c["finding"])
            tables.setdefault(key, set()).add(_bare(table))
    # a column that is a row key (or a time) in as many tables as it is a shared filter is not an owner: `id`
    for key in [k for k in stmts if len(other_tables.get(k) or ()) >= len(tables[k])]:
        stmts.pop(key)
        tables.pop(key)
    least_s, least_t = max(int(cfg["tenant_min_statements"]), 1), max(int(cfg["tenant_min_tables"]), 1)
    # a tie goes to the column defined earlier in its tables (an owner comes before what it owns: tenant, then subscriber)
    pos: dict[str, list[int]] = {}
    for t in (profile or {}).get("tables") or []:
        for i, c in enumerate(t.get("columns") or []):
            if str(c.get("name") or "").lower() in stmts:
                pos.setdefault(str(c["name"]).lower(), []).append(i)
    ranked = sorted(stmts, key=lambda k: (-len(tables[k]), -len(stmts[k]), sum(pos.get(k) or [1e9]) / len(pos.get(k) or [1]), k))
    named = str(cfg.get("tenant_column") or "").strip().lower()
    if named:
        # the owner column named in the settings: the counts still said, the choice is the setting's
        ranked = [k for k in ranked if k == named] + [k for k in ranked if k != named]
        least_named = True
    else:
        least_named = False
    counts = [{"column": k, "statements": len(stmts[k]), "tables": len(tables[k])} for k in ranked]
    fit = [x for x in counts if (least_named and x["column"] == named) or (x["statements"] >= least_s and x["tables"] >= least_t)]
    base = {"statements_checked": checked, "min_statements": least_s, "min_tables": least_t,
            **({"not_tenant": dict(sorted(excluded.items())[:10])} if excluded else {})}
    if not fit:
        return {"column": None, "why": "no equality-bound column is shared by enough statements and tables", "others": counts[:5], **base}
    # one owner column per table: a second name of the tenant (`tenant` beside `tenant_id`) on tables the first is not on
    picked, held = [], set()
    for x in fit:
        if len(picked) >= max(int(cfg["tenant_max_columns"]), 1):
            break
        if tables[x["column"]] & held:
            continue
        if picked and x["statements"] < float(cfg["tenant_extra_min_share"]) * picked[0]["statements"]:
            continue        # a filter of a few statements (a run id) is not a second name of the owner
        picked.append(x)
        held |= tables[x["column"]]
    names = [x["column"] for x in picked]
    return {**picked[0], "columns": names, "picked": picked, "statements": sum(x["statements"] for x in picked),
            "tables": len(held), "others": [x for x in counts if x["column"] not in names][:5], **base}


# ---------------------------------------------------------------------------- the large tenant's value

def _unwrap(t: str) -> str:
    t = str(t or "").strip()
    while True:
        m = re.match(r"^(?:Nullable|LowCardinality)\((.*)\)$", t)
        if not m:
            return t
        t = m.group(1).strip()


# The choice of the scan's first bench of an engine, for its later benches in the same process (the proof of the agent's
# findings measures a handful of statements: too few to choose from, but they filter on the same owner column).
_CHOSEN: dict[str, dict] = {}


def choose_carried(rank: dict, profile: dict, cfg: dict) -> dict:
    engine = str(rank.get("engine") or (rank.get("candidates") or [{}])[0].get("engine") or "")
    out = choose(rank.get("candidates") or [], profile, cfg)
    if out.get("column"):
        _CHOSEN.setdefault(engine, out)
        return out
    before = _CHOSEN.get(engine) or (next(iter(_CHOSEN.values())) if len(_CHOSEN) == 1 else None)
    if not before:
        return out
    cols = set(before.get("columns") or [before["column"]])
    n = [c for c in rank.get("candidates") or [] if any(col.lower() in cols for _, col, _ in bindings(c, profile))]
    if not n:
        return {**out, "why": f"{out.get('why')}; the column chosen before ({', '.join(sorted(cols))}) filters none of these statements"}
    return {**before, "carried": True, "statements_here": len(n)}


def value_for(col_type: str) -> tuple[str, object] | None:
    """(kind, value) of the large tenant for a column of this type, or None when the type holds no tenant id."""
    t = _unwrap(col_type)
    low = t.lower()
    if low == "uuid":
        return "uuid", UUID_VALUE
    if re.match(r"^(smallint|int2|u?int16)$", low):
        return "int", SMALL_INT_VALUE
    if re.match(r"^(integer|int|int4|bigint|int8|serial|bigserial|numeric|decimal|u?int(32|64|128|256))\b", low) and "[]" not in low:
        return "int", INT_VALUE
    m = re.match(r"^(?:character varying|varchar|character|char)\((\d+)\)$", low)
    if m:
        return ("text", UUID_VALUE) if int(m.group(1)) >= len(UUID_VALUE) else None
    if low in ("text", "string", "citext", "character varying", "varchar"):
        return "text", UUID_VALUE
    return None


def literal(kind: str, value, engine: str, col_type: str) -> str:
    if kind == "int":
        return str(int(value))
    v = str(value).replace("'", "''")
    if engine == "postgres":
        return f"'{v}'::{'uuid' if kind == 'uuid' else 'text'}"
    return f"'{v}'"


# ---------------------------------------------------------------------------- growing a table in place

def _pg_q(name: str) -> str:
    from .engines.postgres import quoted
    return quoted(name)


def _ch_col(name: str) -> str:
    """One column, quoted whole: a Nested column's parts are named `parent.child`."""
    return "`" + name.replace("`", "") + "`"


def _ch_q(name: str) -> str:
    from .datagen import ident
    return ".".join(ident(p) for p in name.replace("`", "").split("."))


_PG_TEXT = ("text", "character varying", "varchar", "character", "citext")
_PG_INT = ("integer", "bigint", "smallint", "numeric")


def _pg_distinct(col: str, typ: str, step: int, span: str, rows: int = 1) -> str | None:
    """A value of the column no other row holds: per step, copy and source row (two source rows may share the value
    when the unique key also holds the tenant column, which every copy now shares)."""
    c = _pg_q(col)
    t = typ.lower()
    if t.startswith(_PG_TEXT):
        return f"{c} || '~t{step}~' || codecop_rn || '~' || codecop_k"
    if t == "uuid":
        return f"md5({c}::text || '~t{step}~' || codecop_rn || '~' || codecop_k)::uuid"
    if t.startswith(_PG_INT):
        return f"{span} + codecop_rn + (codecop_k - 1) * {int(rows)}"
    return None


def _pg_per_copy(col: str, typ: str, gk: str) -> str | None:
    c = _pg_q(col)
    t = typ.lower()
    if t.startswith(_PG_TEXT):
        return f"{c} || '~c' || {gk}"
    if t == "uuid":
        return f"md5({c}::text || '~c' || {gk})::uuid"
    if t == "bigint":
        return f"{c} + {gk} * 1000000000000"
    return None


def _ch_per_copy(expr: str, typ: str, gk: str) -> str | None:
    t = _unwrap(typ)
    if t == "String":
        return f"CAST(concat({expr}, '~c', toString({gk})) AS {typ})"
    if t == "UUID":
        return f"reinterpretAsUUID(sipHash128(toString({expr}), {gk}))"
    if t in ("Int64", "UInt64"):
        return f"{expr} + {gk} * 1000000000000"
    return None


class Grower:
    """One table of the group grown in place for the large tenant, and put back as it was loaded."""

    def __init__(self, sb, table: str, column: str, unique_cols: set[str], key_cols: set[str] | None = None):
        self.sb, self.table, self.column, self.unique_cols = sb, table, column, {u.lower() for u in unique_cols}
        # the other key columns (a subscriber, a session): copy 1 keeps their values, so a statement's own filter on one
        # still finds its rows; each later copy gets values of its own, so a join on the tenant and such a key pairs a copy
        # with the same copy only (a tenant with more subscribers, not the same subscribers repeated)
        self.key_cols = {k.lower() for k in key_cols or ()} - {column.lower()} - self.unique_cols
        self.copies_done = 0
        self.engine = getattr(sb, "engine", "")
        self.real = sb._name(table) if hasattr(sb, "_name") else table
        self.rows = 0               # the large tenant's rows now
        self.parts_before: list[str] | None = None
        self.why = ""
        self.kind, self.value, self.lit = "", None, ""
        self.steps = 0
        # the seed: the large tenant's rows are copies of the rows a typical tenant of the statements owns (their fixture's
        # owner value), so the statements' other filters (subscriber = X) hold for the large tenant too; those filter
        # columns keep their values in every copy
        self.seed_value = None
        self.filter_cols: set[str] = set()
        self.seed_where = ""
        self.seed_rows = 0
        self.keep_first: set[str] = set()

    def prepare(self) -> bool:
        types = self.sb.column_types(self.real)
        col = next((c for c in types if c.lower() == self.column.lower()), None)
        if col is None:
            self.why = "column_not_in_table"
            return False
        self.column = col
        got = value_for(types[col])
        if got is None:
            self.why = f"type_holds_no_tenant_id ({types[col]})"
            return False
        self.kind, self.value = got
        self.lit = literal(self.kind, self.value, self.engine, types[col])
        self.types = types
        q = self._q()
        if int((self.sb.rows(f"SELECT count(*) AS n FROM {q} WHERE {self._c(col)} = {self.lit}") or [{"n": 0}])[0]["n"] or 0):
            self.why = "large_tenant_value_taken"
            return False
        self.base_rows = int((self.sb.rows(f"SELECT count(*) AS n FROM {q}") or [{"n": 0}])[0]["n"] or 0)
        if self.base_rows <= 0:
            self.why = "empty_table"
            return False
        self.key_cols -= {f.lower() for f in self.filter_cols}
        if self.seed_value is not None:
            try:
                seed = literal(self.kind, self.seed_value, self.engine, types[col])
            except (TypeError, ValueError):
                seed = ""
            try:
                n = int((self.sb.rows(f"SELECT count(*) AS n FROM {q} WHERE {self._c(col)} = {seed}") or [{"n": 0}])[0]["n"] or 0) if seed else 0
            except Exception:   # noqa: BLE001 -- the value does not fit the column: copied from every row instead
                n = 0
            if n:
                self.seed_where, self.seed_rows, self.base_rows = f"{self._c(col)} = {seed}", n, n
        if self.engine == "clickhouse":
            from .datagen import ident  # noqa: F401
            w = self.sb._where(self.real)
            self.parts_before = [r["name"] for r in self.sb.rows(
                "SELECT name FROM system.parts WHERE database = {d:String} AND table = {t:String} AND active", w)]
        elif self.engine == "postgres":
            if not self._pg_plan():
                return False
        else:
            self.why = f"engine_not_supported ({self.engine})"
            return False
        return True

    def _q(self) -> str:
        return _pg_q(self.real) if self.engine == "postgres" else _ch_q(self.real)

    def _c(self, col: str) -> str:
        return _pg_q(col) if self.engine == "postgres" else _ch_col(col)

    def _pg_plan(self) -> bool:
        """The columns to copy, and one column of each unique index made distinct per copy (advisor_growth's rule)."""
        q = self._q()
        cols = self.sb.rows(f"SELECT a.attname AS name, format_type(a.atttypid, a.atttypmod) AS type, a.attidentity AS ident, a.attnum AS num "
                            f"FROM pg_attribute a WHERE a.attrelid = '{q}'::regclass AND a.attnum > 0 AND NOT a.attisdropped "
                            "AND a.attgenerated = '' ORDER BY a.attnum")
        by_num = {int(c["num"]): c for c in cols}
        self.pg_cols = cols
        distinct: set[str] = {c["name"] for c in cols if c["name"].lower() in self.unique_cols and c["name"] != self.column
                              and _pg_distinct(c["name"], c["type"], 0, "1")}
        no_owner: set[str] = set(distinct)      # distinct columns of a unique key without the owner column
        picked_owner: set[str] = set()
        for u in self.sb.rows(f"SELECT array_to_string(i.indkey, ' ') AS keys FROM pg_index i WHERE i.indrelid = '{q}'::regclass AND i.indisunique"):
            keys = [int(x) for x in str(u.get("keys") or "").split() if x.strip()]
            names = [by_num[k]["name"] for k in keys if k in by_num]
            if any(n in distinct for n in names):
                if self.column not in names:
                    no_owner.update(n for n in names if n in distinct)
                continue
            fl = {f.lower() for f in self.filter_cols}
            fits = [by_num[k]["name"] for k in keys if k in by_num and by_num[k]["name"] != self.column
                    and _pg_distinct(by_num[k]["name"], by_num[k]["type"], 0, "1")]
            # a column no statement filters on first: a filter column made distinct no longer matches the statement
            pick = next((n for n in fits if n.lower() not in fl), None) or next(iter(fits), None)
            if pick is None:
                self.why = "unique_key_not_grown"
                return False
            distinct.add(pick)
            (picked_owner if self.column in names else no_owner).add(pick)
        self.distinct = distinct
        # a unique key that holds the owner column: the first copy keeps the source row's values (the large tenant's owner
        # value already sets it apart), so a statement that filters on that column still finds a row
        self.keep_first = picked_owner - no_owner
        return True

    def grow_to(self, rows: int, rounds: int = 4, enough: float = 0.5) -> bool:
        """The tenant at `rows` rows. Rows the table drops on insert (a TTL, a deduplicating engine) are added again, up to
        `rounds` times; at least `enough` of the size counts (the curve records the rows the tenant really owns)."""
        for _ in range(max(int(rounds), 1)):
            before = self.rows
            self._add(rows)
            if self.rows >= rows or self.rows <= before:
                break
        return self.rows >= rows * enough

    def _add(self, rows: int) -> None:
        add = int(rows) - self.rows
        if add <= 0:
            return
        copies = max(math.ceil(add / self.base_rows), 1)
        self.steps += 1
        q, step = self._q(), self.steps
        seed = f" AND {self.seed_where}" if self.seed_where else ""
        gk = f"({self.copies_done} + codecop_k)" if self.engine == "postgres" else f"({self.copies_done + 1} + g.number)"
        self.copies_done += copies
        if self.engine == "postgres":
            exprs, names = [], []
            for c in self.pg_cols:
                name = c["name"]
                names.append(_pg_q(name))
                if name == self.column:
                    exprs.append(self.lit)
                elif name in self.distinct:
                    span = f"(SELECT coalesce(max(abs({_pg_q(name)})), 0) + 1 FROM {q})"
                    d = _pg_distinct(name, c["type"], step, span, self.base_rows)
                    exprs.append(f"CASE WHEN {gk} >= 2 THEN {d} ELSE {_pg_q(name)} END" if name in self.keep_first else d)
                elif name.lower() in self.key_cols and _pg_per_copy(name, c["type"], gk):
                    exprs.append(f"CASE WHEN {gk} >= 2 THEN {_pg_per_copy(name, c['type'], gk)} ELSE {_pg_q(name)} END")
                else:
                    exprs.append(_pg_q(name))
            over = " OVERRIDING SYSTEM VALUE" if any(c.get("ident") == "a" for c in self.pg_cols) else ""
            self.sb.execute(f"INSERT INTO {q} ({', '.join(names)}){over} SELECT {', '.join(exprs)} FROM "
                            f"(SELECT *, row_number() OVER () AS codecop_rn FROM {q} WHERE {_pg_q(self.column)} IS DISTINCT FROM {self.lit}{seed} "
                            f"LIMIT {self.base_rows}) s, "
                            f"generate_series(1, {copies}) AS g(codecop_k) LIMIT {add}")
            self.sb.execute(f"ANALYZE {q}")
        else:
            cols = list(self.types)
            exprs = []
            for name in cols:
                c = _ch_col(name)
                if name == self.column:
                    exprs.append(f"CAST({self.lit} AS {self.types[name]}) AS {c}")
                elif name.lower() in self.unique_cols and re.match(r"^(?:Nullable\()?(?:LowCardinality\()?String", self.types[name]):
                    exprs.append(f"concat(s.{c}, '~t{step}~', toString(rowNumberInAllBlocks())) AS {c}")
                elif name.lower() in self.unique_cols and re.match(r"^(?:Nullable\()?U?Int(32|64|128|256)\b", self.types[name]):
                    exprs.append(f"s.{c} + ({step} * 1000000000 + rowNumberInAllBlocks()) * 1000 AS {c}")
                elif name.lower() in self.key_cols and _ch_per_copy(f"s.{c}", self.types[name], gk):
                    exprs.append(f"if({gk} >= 2, {_ch_per_copy(f's.{c}', self.types[name], gk)}, s.{c}) AS {c}")
                else:
                    exprs.append(f"s.{c} AS {c}")
            self.sb.execute(f"INSERT INTO {q} ({', '.join(_ch_col(x) for x in cols)}) SELECT {', '.join(exprs)} FROM "
                            f"(SELECT * FROM {q} WHERE {_ch_col(self.column)} != {self.lit}{seed} LIMIT {self.base_rows}) AS s "
                            f"CROSS JOIN numbers({copies}) AS g LIMIT {add} SETTINGS max_partitions_per_insert_block = 0")
        self.rows = int((self.sb.rows(f"SELECT count(*) AS n FROM {q} WHERE {self._c(self.column)} = {self.lit}") or [{"n": 0}])[0]["n"] or 0)

    def restore(self) -> bool:
        """The added rows removed: the table as loaded. False when that could not be done (the table is then reloaded)."""
        if not self.steps:
            return True
        q = self._q()
        try:
            if self.engine == "postgres":
                self.sb.execute(f"DELETE FROM {q} WHERE {_pg_q(self.column)} = {self.lit}")
                self.sb.execute(f"VACUUM (ANALYZE) {q}")
            else:
                w = self.sb._where(self.real)
                now = [r["name"] for r in self.sb.rows(
                    "SELECT name FROM system.parts WHERE database = {d:String} AND table = {t:String} AND active", w)]
                if set(self.parts_before or []) - set(now):
                    return False        # a part that was there before is gone (merged with the new ones): reload
                for p in sorted(set(now) - set(self.parts_before or [])):
                    self.sb.execute(f"ALTER TABLE {q} DROP PART '{p}'")
            left = int((self.sb.rows(f"SELECT count(*) AS n FROM {q} WHERE {self._c(self.column)} = {self.lit}") or [{"n": 0}])[0]["n"] or 0)
            return left == 0
        except Exception:       # noqa: BLE001 -- the table is reloaded by a later group instead
            return False

    def added_bytes(self, rows: int) -> int:
        try:
            st = self.sb.table_stats(self.real)
            per = float(st.get("bytes_on_disk") or 0) / max(int(st.get("rows") or 1), 1)
        except Exception:       # noqa: BLE001
            return 0
        return int(per * max(rows - self.rows, 0))


# ---------------------------------------------------------------------------- measuring

def _numbers(m) -> dict:
    d = m.to_dict() if hasattr(m, "to_dict") else dict(m or {})
    return {k: d.get(k) for k in ("ok", "read_rows", "read_bytes", "result_rows", "duration_ms", "error") if d.get(k) is not None}


def _n(x) -> str:
    return f"{x / 1e6:g}M" if x >= 1e6 else f"{x / 1e3:g}k" if x >= 1e3 else str(x)


def growth(curve: list[dict]) -> dict:
    """How the cost grows with the tenant's rows, from the first and last point of the curve: the exponent of
    bytes read (and time) against rows owned. Near 0: flat (a lookup); near 1: linear (reads the tenant's rows)."""
    over = next((p for p in curve if not p.get("ok") and p.get("tenant_rows")), None)
    if over is not None:
        g = growth([p for p in curve if p.get("ok")])
        return {**g, "shape": f"over the time limit at {_n(over['tenant_rows'])} rows", "over_at": over["tenant_rows"]}
    pts = [p for p in curve if p.get("ok") and p.get("tenant_rows")]
    if pts and all(not p.get("read_rows") and not p.get("result_rows") and not p.get("changed_rows") for p in pts):
        return {"shape": "no tenant rows matched"}
    if len(pts) < 2:
        return {}
    a, b = pts[0], pts[-1]
    ra, rb = a.get("rows_owned") or a["tenant_rows"], b.get("rows_owned") or b["tenant_rows"]
    span = math.log(rb / ra) if ra and rb > ra else 0
    if span <= 0:
        return {}
    out = {}
    for key, name in (("read_bytes", "bytes"), ("duration_ms", "time")):
        x, y = float(a.get(key) or 0), float(b.get(key) or 0)
        if x > 0 and y > 0:
            out[f"{name}_exponent"] = round(math.log(y / x) / span, 2)
    e = out.get("bytes_exponent", out.get("time_exponent"))
    if all(not p.get("read_rows") and not p.get("result_rows") for p in pts):
        # the statement's other filters hold none of the tenant's rows: what its rows cost was not seen
        out["shape"] = "no tenant rows matched"
    elif e is not None:
        out["shape"] = "flat" if e < 0.2 else "grows with the tenant" if e < 0.8 else "linear" if e <= 1.3 else "faster than linear"
    return out


def line(rec: dict) -> str:
    """The curve in one line: `org_id: 10k 1.2 ms 3 MB -> 1M 95 ms 300 MB (linear)`."""
    lt = rec or {}
    if not lt.get("curve"):
        return ""

    def n(x):
        return f"{x / 1e6:g}M" if x >= 1e6 else f"{x / 1e3:g}k" if x >= 1e3 else str(x)

    def b(x):
        x = float(x or 0)
        return f"{x / 1e9:.1f} GB" if x >= 1e9 else f"{x / 1e6:.1f} MB" if x >= 1e6 else f"{x / 1e3:.0f} kB"
    pts = " -> ".join(f"{n(p['tenant_rows'])} {float(p.get('duration_ms') or 0):.1f} ms {b(p.get('read_bytes'))}"
                      for p in lt["curve"] if p.get("ok"))
    shape = (lt.get("growth") or {}).get("shape")
    return f"large tenant ({lt.get('column')}): {pts}" + (f" ({shape})" if shape else "") + \
        (f"; read side only: the write {lt['read_side_only']}" if lt.get("read_side_only") else "")


def budget_s(cfg: dict, state: dict) -> float:
    """The stage's time budget so far: tenant_max_seconds, raised by tenant_seconds_per_statement for every statement bound
    to the column (0: no budget). It only decides which curve-only statements are measured; it never stops the scan."""
    base = float(cfg.get("tenant_max_seconds") or 0)
    if not base:
        return 0.0
    got = base + float(cfg.get("tenant_seconds_per_statement") or 0) * int(state.get("statements") or 0)
    state["budget_s"] = round(got)
    return got


def measure_findings(sb, g_rank: dict, g_findings: list[dict], g_tables: list[dict], profile: dict, choice: dict,
                     settings: dict | None, log, state: dict, on_event=None) -> None:
    """The large-tenant curve of every statement of this load group bound to the chosen column (see the module doc).
    `state`: the run's counts, carried across groups ({measured, statements, not_measured: {why: n}}). `on_event`: the
    bench's live events (`tenant_progress`, at most one every PROGRESS_EVERY_S seconds and the last), so a stage that can
    take many minutes is not silent on the run page."""
    from . import bench as B
    from . import winrules
    cfg = cfg_of(settings)
    columns = list((choice or {}).get("columns") or ([choice["column"]] if (choice or {}).get("column") else []))
    if not columns or not cfg["tenant_curve"]:
        return
    sizes = sizes_of(cfg)
    if not sizes:
        return
    by_finding = {f["finding"]: f for f in g_findings}
    loaded = {t["name"]: t for t in g_tables if t.get("ok")}
    todo = []
    for c in g_rank["candidates"]:
        rec = by_finding.get(c["finding"])
        if rec is None:
            continue
        if isinstance(c.get("write"), dict):
            if not cfg["tenant_writes"]:
                continue
            bound = write_bindings(c, columns)
            if not bound and has_fix(c, rec, cfg):
                # filters by a key or other column, not the owner: the tenant's size does not change which rows it touches
                state["writes_with_fix_no_owner"] = state.get("writes_with_fix_no_owner", 0) + 1
        else:
            bound = [(t, col, p) for t, col, p in bindings(c, profile) if col.lower() in columns]
        if not bound:
            continue
        column = bound[0][1].lower()
        state["statements"] = state.get("statements", 0) + 1
        if not (rec.get("baseline") or {}).get("ok"):
            rec["large_tenant"] = {"measured": False, "why": "baseline_not_measured", "column": column}
            state.setdefault("not_measured", {}).setdefault("baseline_not_measured", 0)
            state["not_measured"]["baseline_not_measured"] += 1
            continue
        cap = int(cfg["tenant_max_statements"] or 0)
        limit_s = budget_s(cfg, state)
        why_not = "tenant_max_statements" if cap and state.get("measured", 0) + len(todo) >= cap else \
            "time_budget" if limit_s and float(state.get("seconds") or 0) >= limit_s else ""
        if why_not and has_fix(c, rec, cfg):
            # a statement with a fix to judge is measured past the stage's caps: they cut curve-only statements only
            state["past_cap_with_fix"] = state.get("past_cap_with_fix", 0) + 1
            why_not = ""
        if why_not:
            rec["large_tenant"] = {"measured": False, "why": why_not, "column": column}
            state.setdefault("not_measured", {}).setdefault(why_not, 0)
            state["not_measured"][why_not] += 1
            continue
        todo.append((c, rec, bound))
    if not todo:
        return
    todo.sort(key=lambda x: not has_fix(x[0], x[1], cfg))       # the statements with a fix to judge first
    # the tables to grow: every loaded table of the group that has the column, which a statement to measure binds
    wanted = sorted({(t, col.lower()) for _, _, bound in todo for t, col, _ in bound})
    seeds = _seeds(todo, profile) if cfg["tenant_seed"] else {}
    kinds = _kinds(profile)
    growers: dict[str, Grower] = {}
    began = time.monotonic()
    sent = {"at": 0.0, "done": 0}         # the last tenant_progress event sent (_progress)
    for t, column in wanted:
        name = next((n for n in loaded if _bare(n) == _bare(t)), None)
        if name is None or _bare(t) in growers:
            continue
        uniques = {col for (tb, col), k in kinds.items() if tb == _bare(name) and k == "unique"}
        keys = {col for (tb, col), k in kinds.items() if tb == _bare(name) and k == "key"}
        g = Grower(sb, name, column, uniques, keys)
        g.seed_value, g.filter_cols = seeds.get(_bare(t), (None, set()))
        try:
            ok = g.prepare()
        except Exception as e:      # noqa: BLE001 -- this table is not grown; said per statement
            ok, g.why = False, f"prepare_failed: {str(e).splitlines()[0][:160] if str(e) else type(e).__name__}"
        growers[_bare(t)] = g
        if not ok:
            log(f"large tenant: {name} not grown ({g.why})")
    # a guessed binding (a table the profile does not describe) on a table without that column is dropped, not a blocker
    todo = [(c, rec, [b for b in bound if getattr(growers.get(_bare(b[0])), "why", "") != "column_not_in_table"] or bound)
            for c, rec, bound in todo]
    ready = {k: g for k, g in growers.items() if not g.why}
    curves: dict[str, list[dict]] = {c["finding"]: [] for c, _, _ in todo}
    last: dict = {}             # finding -> the baseline measured at the largest size reached
    params_of: dict[str, dict] = {}
    for c, rec, bound in todo:
        g = next((ready.get(_bare(t)) for t, _, _ in bound if _bare(t) in ready), None)
        column = bound[0][1].lower()
        if g is None:
            why = next((growers[_bare(t)].why for t, _, _ in bound if _bare(t) in growers), "table_not_loaded")
            code = why.split(" ")[0].rstrip(":")
            rec["large_tenant"] = {"measured": False, "why": code, "detail": why, "column": column}
            state.setdefault("not_measured", {}).setdefault(code, 0)
            state["not_measured"][code] += 1
            continue
        p = dict(c.get("params") or {})
        for t, _, name in bound:
            own = ready.get(_bare(t)) or g
            p[name] = int(own.value) if own.kind == "int" else str(own.value)
        params_of[c["finding"]] = p
    timeout_before = getattr(sb, "statement_timeout_s", None)
    if float(cfg["tenant_statement_timeout_s"] or 0) > 0 and timeout_before is not None and hasattr(sb, "set_statement_timeout"):
        sb.set_statement_timeout(min(float(cfg["tenant_statement_timeout_s"]), float(timeout_before)))
    try:
        free = sb.free_bytes() if hasattr(sb, "free_bytes") else 0
        stopped: set[str] = set()      # read and returned nothing for the tenant: its other filters hold none of its rows
        capped: set[str] = set()       # curve-only statements stopped by the stage's time budget (budget_s)
        write_failed: dict[str, str] = {}
        write_cache = getattr(sb, "_codecop_write_cache", None)
        sb._codecop_write_cache = None  # the write bench's sampled rows are the typical tenant's: sampled again here
        for size in sizes:
            # only the tables a statement still to measure reads are grown further
            needed = {_bare(t) for c, _, bound in todo if c["finding"] in params_of and c["finding"] not in stopped for t, _, _ in bound}
            if not needed:
                break
            limit_s = budget_s(cfg, state)
            if limit_s and float(state.get("seconds") or 0) + time.monotonic() - began > limit_s:
                # past the stage's time: the curve-only statements stop here; those with a fix to judge grow on
                cut = [c["finding"] for c, rec, _ in todo if c["finding"] not in stopped and not has_fix(c, rec, cfg)]
                if cut:
                    stopped.update(cut)
                    capped.update(cut)
                    # said in short on the run line: how many stopped before this size for the time budget
                    left = state.setdefault("left_at", {})
                    left[str(size)] = left.get(str(size), 0) + len(cut)
                needed = {_bare(t) for c, _, bound in todo if c["finding"] in params_of and c["finding"] not in stopped for t, _, _ in bound}
                if not needed:
                    break
            need = sum(g.added_bytes(size) for k, g in ready.items() if k in needed)
            if free and need > free * float(cfg["tenant_disk_share"]):
                log(f"large tenant: {size:,} rows not grown: about {need / 1e6:,.0f} MB, over {float(cfg['tenant_disk_share']):.0%} "
                    f"of the free disk ({free / 1e6:,.0f} MB; setting tenant_disk_share)")
                state.setdefault("sizes_not_grown", {})[str(size)] = "disk"
                for k, g in ready.items():      # the saved test data record says where each table stopped and why
                    if k in needed and not g.why:
                        g.asked, g.stop_note = size, f"disk: about {need / 1e6:,.0f} MB, over the tenant_disk_share of the free disk"
                break
            t_grow = time.monotonic()
            for k, g in ready.items():
                if g.why or k not in needed:
                    continue
                g.asked = size          # the size this table was last asked to reach (saved test data record)
                try:
                    if not g.grow_to(size):
                        g.why = f"fewer_rows ({g.rows:,} of {size:,})"
                except Exception as e:      # noqa: BLE001 -- this table's curve stops at the size before
                    g.why = f"grow_failed: {str(e).splitlines()[0][:160] if str(e) else type(e).__name__}"
                if g.why:
                    log(f"large tenant: {g.real} not grown to {size:,} rows ({g.why})")
                    state.setdefault("sizes_not_grown", {}).setdefault(str(size), []).append(g.why.split(" ")[0])
            state["grow_s"] = round(float(state.get("grow_s") or 0) + time.monotonic() - t_grow, 1)
            at_size = 0
            for c, rec, bound in todo:
                mine = [ready.get(_bare(t)) for t, _, _ in bound if _bare(t) in ready]
                if c["finding"] not in params_of or c["finding"] in stopped or not mine or any(g.why for g in mine):
                    continue
                if isinstance(c.get("write"), dict):
                    m, wrec = _write_run(sb, c, mine, settings, log, with_variants=False)
                    if wrec is None or not m.ok:
                        stopped.add(c["finding"])
                        if not curves[c["finding"]]:
                            write_failed[c["finding"]] = "write_not_run" if wrec is None else \
                                f"write_failed: {str((wrec.get('baseline') or {}).get('error') or '')[:160]}"
                            continue
                else:
                    m = sb.measure(c["baseline_sql"], params_of[c["finding"]], 1)
                owned = min(g.rows for g in mine)
                curves[c["finding"]].append({"tenant_rows": size, **({"rows_owned": owned} if owned != size else {}), **_numbers(m),
                                             **({"changed_rows": m.write_rows} if hasattr(m, "write_rows") else {})})
                last[c["finding"]] = m
                at_size += 1
                if m.ok and not m.read_rows and not m.result_rows and not _write_changed(m):
                    stopped.add(c["finding"])
                if not m.ok:
                    stopped.add(c["finding"])      # over the time limit (or failed) at this size: not run at larger ones
            if not at_size:
                break
            _say(on_event, "tenant_size", f"large tenant: {at_size} of {len(todo)} statements measured at {size:,} rows for one tenant",
                 {"size": size, "statements": at_size, "total": len(todo), "elapsed_s": round(time.monotonic() - began)})
        # the variants at the largest size the tables reached
        for c, rec, bound in todo:
            curve = curves.get(c["finding"]) or []
            if c["finding"] not in params_of:
                continue
            column = bound[0][1].lower()
            if not curve:
                why = write_failed.get(c["finding"]) or \
                    next((ready[_bare(t)].why for t, _, _ in bound if _bare(t) in ready and ready[_bare(t)].why), "not_grown")
                code = why.split(" ")[0].rstrip(":")
                rec["large_tenant"] = {"measured": False, "why": code, "detail": why, "column": column}
                state.setdefault("not_measured", {}).setdefault(code, 0)
                state["not_measured"][code] += 1
                continue
            out = {"measured": True, "column": column, "curve": curve, "growth": growth(curve)}
            if isinstance(c.get("write"), dict) and not any(p.get("changed_rows") for p in curve):
                # the write changed no row at any size (its other values meet none of the tenant's rows): the curve is of
                # what it reads to find them, not of what it writes
                typical = (((rec.get("baseline") or {}).get("write") or {}).get("affected_rows")) or 0
                out["read_side_only"] = "changed no rows, as on the typical run" if not typical else "changed no rows for the large tenant"
                state["write_read_side_only"] = state.get("write_read_side_only", 0) + 1
            if out["growth"].get("shape") == "no tenant rows matched" and not ((rec.get("baseline") or {}).get("result_rows") or 0):
                # the typical run returns nothing either: the statement's own values meet no row, not a gap of the tenant's rows
                out["growth"]["shape"] = "nothing matched, as on the typical run"
            if c["finding"] in capped:
                out["stopped"] = "time_budget"
            elif c["finding"] in stopped:
                out["stopped"] = "over_time_limit" if not curve[-1].get("ok") else "no_tenant_rows_matched"
            elif isinstance(c.get("write"), dict):
                if cfg["tenant_variants"] and curve[-1].get("ok") and c.get("variants"):
                    mine = [ready.get(_bare(t)) for t, _, _ in bound if _bare(t) in ready]
                    _, wrec = _write_run(sb, c, mine, settings, log, with_variants=True)
                    out["variants"] = _write_labels(c, rec, wrec, winrules, log)
                    out["variants_at"] = curve[-1]["tenant_rows"]
            elif cfg["tenant_variants"] and curve[-1].get("ok"):
                out["variants"] = _variants(sb, c, rec, last[c["finding"]], params_of[c["finding"]], B, winrules, log)
                if cfg["tenant_advisor"]:
                    adv = _advisor_variants(sb, c, last[c["finding"]], params_of[c["finding"]], B, winrules, log)
                    if adv:
                        out["advisor"] = adv
                out["variants_at"] = curve[-1]["tenant_rows"]
            rec["large_tenant"] = out
            _count_labels(state, c["finding"], out)
            k = (out.get("growth") or {}).get("shape") or "one size only"
            state.setdefault("shapes", {})[k] = state.get("shapes", {}).get(k, 0) + 1
            state["measured"] = state.get("measured", 0) + 1
            log(f"{c['finding']} {line(out)}")
            _progress(on_event, todo, c, column, began, sent)
        _progress(on_event, todo, None, "", began, sent, final=True)
    finally:
        sb._codecop_write_cache = write_cache if "write_cache" in locals() else getattr(sb, "_codecop_write_cache", None)
        if timeout_before is not None and hasattr(sb, "set_statement_timeout"):
            sb.set_statement_timeout(float(timeout_before))
        from . import testdata
        for g in growers.values():      # how far each table grew and why it stopped (the saved test data record)
            testdata.note_grow(sb, g.table, getattr(g, "asked", 0) or sizes[0], g.rows, g.why or getattr(g, "stop_note", ""))
        t_restore = time.monotonic()
        dirty = [g.real for g in ready.values() if not g.restore()]
        state["restore_s"] = round(float(state.get("restore_s") or 0) + time.monotonic() - t_restore, 1)
        for name in dirty:
            if isinstance(getattr(sb, "loaded", None), dict):
                sb.loaded.pop(name, None)       # a later run loads it again
            for t in g_tables:
                if t["name"] == name:
                    t["changed_in_place"] = True     # not kept for the next group (bench.run)
        if dirty:
            log(f"large tenant: {len(dirty)} table(s) could not be put back as loaded; they are loaded again when read: {', '.join(dirty)}")
        state["seconds"] = round(state.get("seconds", 0) + time.monotonic() - began, 1)


PROGRESS_EVERY_S = 15.0


def _say(on_event, name: str, label: str, counts: dict) -> None:
    """One live event; never raises: progress is not worth failing a measurement for."""
    if on_event is None:
        return
    try:
        on_event(name, label, counts)
    except Exception:       # noqa: BLE001
        pass


def _progress(on_event, todo: list, cand: dict | None, column: str, began: float, sent: dict, final: bool = False) -> None:
    """A live event for the statements whose large-tenant curve and fixes are done: at most one every PROGRESS_EVERY_S
    seconds, and the last one once the group is done (`final`), unless it was already sent."""
    now = time.monotonic()
    if not final:
        sent["done"] += 1
        sent["table"] = str(((cand or {}).get("write") or {}).get("target") or next(iter((cand or {}).get("tables") or []), "") or "")
        sent["column"] = column
        if now - sent["at"] < PROGRESS_EVERY_S:
            return
    elif sent["done"] == sent.get("sent_done", 0):
        return
    sent["at"], sent["sent_done"] = now, sent["done"]
    _say(on_event, "tenant_progress", f"large tenant: {sent['done']} of {len(todo)} statements done",
         {"done": sent["done"], "total": len(todo), "column": sent.get("column", ""), "table": sent.get("table", ""),
          "elapsed_s": round(now - began)})


def has_fix(cand: dict, rec: dict, cfg: dict) -> bool:
    """Whether the statement has a fix the stage judges for the large tenant: a variant that ran on the typical run, or an
    advisor index measured on it."""
    for vr in rec.get("variants") or []:
        if vr.get("verdict") not in NOT_RUN and not vr.get("setup_error"):
            return True
    if cfg.get("tenant_advisor") and not isinstance(cand.get("write"), dict):
        from . import advisor_bench
        return bool(advisor_bench.SERVED.get(cand.get("finding")))
    return False


def write_bindings(cand: dict, columns: list[str]) -> list[tuple[str, str, str]]:
    """(table, column, slot) of a write statement's slots on the owner column (its WHERE, its inserted or set values)."""
    wd = cand.get("write") or {}
    out = []
    for name, sl in (wd.get("slots") or {}).items():
        col = str(sl.get("column") or "").lower()
        if col in columns and sl.get("role") in ("where", "insert", "set") and (sl.get("role") != "where" or sl.get("op") in (None, "eq")):
            out.append((sl.get("table") or wd.get("target") or "", col, name))
    return sorted({b for b in out if b[0]})


def _write_run(sb, cand: dict, growers: list, settings: dict | None, log, with_variants: bool):
    """The write measured for the large tenant, inside the write bench's own rolled-back transaction (PostgreSQL, SQLite)
    or on a copy of the table (ClickHouse): its WHERE and owner values are the large tenant's. (measurement, record), or
    (None, None) when it could not run."""
    from . import writebench
    from .engines.base import Measurement
    pinned = {}
    for g in growers:
        if g is not None and g.value is not None:
            pinned[g.column.lower()] = int(g.value) if g.kind == "int" else str(g.value)
    c = cand if with_variants else {**cand, "variants": []}
    try:
        got = writebench.bench_write(sb, c, 1, lambda m: None, settings=(cand.get("write") or {}).get("settings"),
                                     floors=(getattr(sb, "floor_bytes", 0), getattr(sb, "floor_rows", 0)), pinned=pinned)
    except Exception as e:      # noqa: BLE001 -- said as not measured for the large tenant
        log(f"{cand['finding']}: the write could not run for the large tenant: {str(e).splitlines()[0][:160] if str(e) else type(e).__name__}")
        return None, None
    base = got.get("baseline") or {}
    m = writebench._as_measurement(base)
    try:
        m.write_rows = int(((base.get("write") or {}).get("affected_rows")) or 0)
    except AttributeError:      # a measurement that takes no new attribute: what the write changed is not said
        pass
    return m, got


def _write_changed(m) -> bool:
    return bool(getattr(m, "write_rows", 0))


def _write_labels(cand: dict, rec: dict, wrec: dict | None, winrules, log) -> list[dict]:
    """The write's variants for the large tenant, labelled against their typical verdicts."""
    out = []
    typical = {v.get("index"): v for v in rec.get("variants") or []}
    for v in (wrec or {}).get("variants") or []:
        vr = typical.get(v.get("index")) or {}
        if vr.get("verdict") in NOT_RUN or vr.get("setup_error"):
            continue
        got = {"index": v.get("index"), "verdict": v.get("verdict"), "reason": v.get("reason"), "results_match": v.get("results_match")}
        label = winrules.large_tenant_label(vr.get("verdict"), v.get("verdict"))
        if label:
            got["label"] = label
            if label == winrules.LARGE_TENANT_SLOWER and vr.get("verdict") == "win":
                vr["measured_verdict"] = vr.get("measured_verdict") or "win"
                vr["verdict"], vr["reason"] = "mixed", f"{vr.get('reason')}; for a large tenant: {v.get('reason')}"
        out.append(got)
        log(f"{cand['finding']} variant {int(v.get('index') or 0) + 1} (write) for a large tenant: {v.get('verdict')}: "
            f"{str(v.get('reason'))[:160]}" + (f" ({label})" if label else ""))
    return out


def _count_labels(state: dict, finding: str, out: dict) -> None:
    """The run's large-tenant judgments by label, one per fix: a variant of a statement, or an advisor index (an index and
    its covering form on the same key columns of the same table are one fix)."""
    for v in out.get("variants") or []:
        if v.get("label"):
            state.setdefault("labels", {}).setdefault(v["label"], []).append({"finding": finding, "fix": f"variant {int(v.get('index') or 0) + 1}"})
    for a in out.get("advisor") or []:
        if a.get("label"):
            state.setdefault("labels", {}).setdefault(a["label"], []).append(
                {"finding": finding, "fix": a.get("name") or a.get("id"), "same_fix": a.get("same_fix") or a.get("name") or a.get("id")})


def labelled_fixes(state: dict, label: str) -> tuple[int, int, int]:
    """(fixes, judgments, statements) under this label: judgments of the same fix (an index and its covering twin, the same
    index on several statements) count once as a fix."""
    rows = ((state or {}).get("labels") or {}).get(label) or []
    fixes = {r.get("same_fix") or f"{r['finding']}:{r['fix']}" for r in rows}
    return len(fixes), len(rows), len({r["finding"] for r in rows})


def _variants(sb, cand: dict, rec: dict, base, params: dict, B, winrules, log) -> list[dict]:
    """Each variant that ran on the typical run, measured for the large tenant and judged as the bench judges."""
    compare = B.Comparison(sb, cand, base, params)
    pages = getattr(sb, "pages_decide", False)
    out = []
    for vr in rec.get("variants") or []:
        i = vr.get("index")
        if i is None or i >= len(cand.get("variants") or []) or vr.get("verdict") in NOT_RUN or vr.get("setup_error"):
            continue
        v = cand["variants"][i]
        if v.get("held_back"):
            continue
        try:
            sb.apply_setup(v.get("setup_sql") or [])
            m = sb.measure(v["sql"], params, 1)
            pending = compare.with_setup(v, m)
        except Exception as e:      # noqa: BLE001 -- this variant is not judged for the large tenant
            sb.undo_setup(v.get("setup_sql") or [])
            out.append({"index": i, "verdict": "failed", "reason": f"setup failed: {str(e)[:200]}"})
            continue
        sb.undo_setup(v.get("setup_sql") or [])
        match, compared = compare.settle(v, m, pending)
        why = compared.removeprefix("not compared: ") if match is None else ""
        said = B.verdict(base, m, v.get("same_results", True), compare.rows_only, sb.floor_bytes, sb.floor_rows, match=match, why=why,
                         pages_decide=pages)
        got = {"index": i, "verdict": said[0], "reason": said[1], "results_match": match if m.ok else None, "measurement": _numbers(m)}
        label = winrules.large_tenant_label(vr.get("verdict"), said[0])
        if label:
            got["label"] = label
            if label == winrules.LARGE_TENANT_SLOWER and vr.get("verdict") == "win":
                # a win for the typical tenant that a large tenant pays for: a trade-off, never a win
                vr["measured_verdict"] = vr.get("measured_verdict") or "win"
                vr["verdict"], vr["reason"] = "mixed", f"{vr.get('reason')}; for a large tenant: {said[1]}"
        out.append(got)
        log(f"{cand['finding']} variant {i + 1} for a large tenant: {said[0]}: {said[1][:160]}" + (f" ({label})" if label else ""))
    return out


def _advisor_variants(sb, cand: dict, base, params: dict, B, winrules, log) -> list[dict]:
    """The access-path advisor's indexes that serve this statement (advisor_bench.SERVED, measured on the typical run in
    this load group), each built on the large tenant's tables and judged as a variant is."""
    from . import advisor_bench
    out, seen = [], set()
    for s in advisor_bench.SERVED.get(cand["finding"]) or []:
        if s["id"] in seen:
            continue
        seen.add(s["id"])
        v = {"sql": cand["baseline_sql"], "setup_sql": s["ddl"], "same_results": True}
        compare = B.Comparison(sb, cand, base, params)
        try:
            sb.apply_setup(s["ddl"])
            m = sb.measure(cand["baseline_sql"], params, 1)
            pending = compare.with_setup(v, m)
        except Exception as e:      # noqa: BLE001 -- this index is not judged for the large tenant
            sb.undo_setup(s["ddl"])
            out.append({"id": s["id"], "name": s.get("name"), "typical": s["verdict"], "verdict": "failed", "reason": f"setup failed: {str(e)[:200]}"})
            continue
        sb.undo_setup(s["ddl"])
        match, compared = compare.settle(v, m, pending)
        why = compared.removeprefix("not compared: ") if match is None else ""
        said = B.verdict(base, m, True, compare.rows_only, sb.floor_bytes, sb.floor_rows, match=match, why=why,
                         pages_decide=getattr(sb, "pages_decide", False))
        got = {"id": s["id"], "name": s.get("name"), "table": s.get("table"), "same_fix": f"{_bare(s.get('table'))}({', '.join(s.get('key') or [])})"
               if s.get("key") else s.get("name"), "typical": s["verdict"], "verdict": said[0],
               "reason": said[1], "results_match": match if m.ok else None, "measurement": _numbers(m)}
        label = winrules.large_tenant_label(s["verdict"], said[0])
        if label:
            got["label"] = label
        out.append(got)
        log(f"{cand['finding']} advisor index {s.get('name')} for a large tenant: typical {s['verdict']}, large {said[0]}: "
            f"{said[1][:140]}" + (f" ({label})" if label else ""))
    return out


def _budget_note(counts: dict) -> str:
    """What the time budget left out, in short: `time budget 2,040 s: 12 not measured at 1M; 48 with a fix measured past it`."""
    left = {k: int(v) for k, v in (counts.get("left_at") or {}).items() if v}
    past = int(counts.get("past_cap_with_fix") or 0)
    unmeasured = int((counts.get("not_measured") or {}).get("time_budget") or 0)
    if not left and not past and not unmeasured:
        return ""
    parts = ([f"{unmeasured} not measured"] if unmeasured else []) + \
        [f"{n} not measured at {_n(int(k))}" for k, n in sorted(left.items(), key=lambda x: int(x[0]))]
    if past:
        parts.append(f"{past} with a fix measured past it")
    return f"; time budget {int(counts.get('budget_s') or 0):,} s (raised with the statements): " + ", ".join(parts)


def summary(doc: dict | None, findings: list[dict]) -> tuple[str, list[str]]:
    """(one line, details on demand) for the run: the column picked and from what counts, how many statements have the
    parameter, how many were measured and why the rest were not, how the measured ones grow, and the variants worth it
    for large tenants only."""
    from .winrules import LARGE_TENANT_ONLY, LARGE_TENANT_SLOWER
    d = doc or {}
    ch = d.get("choice") or {}
    if not ch:
        return "", []
    if not ch.get("column"):
        return (f"Large tenant: no tenant column ({ch.get('why') or 'off'}; {ch.get('statements_checked', 0)} statements checked, "
                f"at least {ch.get('min_statements')} statements on {ch.get('min_tables')} tables needed)"), \
            [f"{x['column']}: {x['statements']} statements, {x['tables']} tables" for x in ch.get("others") or []]
    counts = d.get("counts") or {}
    if "shapes" in counts:
        # the bench's own counts (bench.json): the same numbers in the report, findings.json and the CLI
        n_measured, n_bound = int(counts.get("measured") or 0), int(counts.get("statements") or 0)
        shapes = dict(counts.get("shapes") or {})
        why = dict(counts.get("not_measured") or {})
    else:
        measured = [f for f in findings if (f.get("large_tenant") or {}).get("measured")]
        bound = [f for f in findings if isinstance(f.get("large_tenant"), dict)]
        n_measured, n_bound = len(measured), len(bound)
        shapes = {}
        for f in measured:
            k = (f["large_tenant"].get("growth") or {}).get("shape") or "one size only"
            shapes[k] = shapes.get(k, 0) + 1
        why = {}
        for f in bound:
            if not f["large_tenant"].get("measured"):
                k = f["large_tenant"].get("why") or "not measured"
                why[k] = why.get(k, 0) + 1
        if "measured" in counts:     # a bench.json from before the shapes were counted: its own totals still win
            n_measured, n_bound = int(counts.get("measured") or 0), int(counts.get("statements") or 0)
            why = dict(counts.get("not_measured") or why)
    # what the bench judged (bench.json), not what the report shows: one count wherever the line is read (a bench.json from
    # before the counts held the labels: from the findings' own records)
    judged_in = counts if "labels" in counts else {}
    # an older record has no key columns: only the same index counts once there, not an index and its covering form
    once = "an index and its covering form counted once" if judged_in else "the same index counted once"
    if not judged_in:
        for f in findings:
            _count_labels(judged_in, f["finding"], {**(f.get("large_tenant") or {}), "advisor": [
                {**a, "same_fix": a.get("same_fix") or a.get("name")} for a in (f.get("large_tenant") or {}).get("advisor") or []]})
    only, judged, on = labelled_fixes(judged_in, LARGE_TENANT_ONLY)
    slower, _, _ = labelled_fixes(judged_in, LARGE_TENANT_SLOWER)
    sizes = "/".join(f"{n / 1e6:g}M" if n >= 1e6 else f"{n / 1e3:g}k" for n in d.get("sizes") or [])
    cols = ", ".join(ch.get("columns") or [ch["column"]])
    text = (f"Large tenant ({cols}, from {ch.get('statements')} statements on {ch.get('tables')} tables): {n_measured} of {n_bound} "
            f"statements measured at {sizes} rows"
            + (" (" + ", ".join(f"{n} {k}" for k, n in sorted(shapes.items(), key=lambda x: -x[1])) + ")" if shapes else "")
            + (f"; not measured: " + ", ".join(f"{n} {k.replace('_', ' ')}" for k, n in sorted(why.items(), key=lambda x: -x[1])) if why else "")
            + (f"; {only} fix(es) {LARGE_TENANT_ONLY} (not counted as wins" + (f"; {judged} judgments on {on} statements, {once}" if judged != only else "") + ")" if only else "")
            + (f"; {slower} fix(es) {LARGE_TENANT_SLOWER}" if slower else "")
            + _budget_note(counts)
            + (f"; {counts['groups_failed']} load group(s) not measured (the stage failed there; see the log)" if counts.get("groups_failed") else "")
            + (f"; {counts['write_read_side_only']} write(s) read side only (changed no rows)" if counts.get("write_read_side_only") else "")
            + (f"; {counts['writes_with_fix_no_owner']} write(s) with a fix not on the owner column (not measured: the "
               f"tenant's size does not change the rows they touch)" if counts.get("writes_with_fix_no_owner") else ""))
    detail = [f"also shared: {x['column']} ({x['statements']} statements, {x['tables']} tables)" for x in ch.get("others") or []]
    detail += [f"not grown at {k} rows: {', '.join(v) if isinstance(v, list) else v}" for k, v in ((d.get("counts") or {}).get("sizes_not_grown") or {}).items()]
    return text, detail
