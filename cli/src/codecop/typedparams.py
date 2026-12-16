"""Typed parameters for any statement from code: every placeholder becomes `{pN:Type}`, typed from the column it is
compared with (the pulled catalog's type, or the repository's own definition), with a value of that type.

Code binds its values in many spellings (`$1`, `?`, `:name`, `%(name)s`, `%s`, `@name`, `@{name}`, ClickHouse's own
`{name:Type}`). A statement planned or run with untyped stand-ins fails for reasons of the stand-in, not of the
statement (ClickHouse: `NULL` compared with a UUID key, `''` given to a DateTime: a common cause of plan
failures). Here each placeholder is read with what is around it:

  col = ?, ? = col, col <> ?, col LIKE ?, col IN (?, ?), col IN ?, col BETWEEN ? AND ?, has(col, ?), f(col) = ?
  LIMIT ? / OFFSET ?                       an unsigned count (100 / 0)
  INTERVAL ? DAY, toIntervalDay(?)         a count (1)
  toDateTime(?), parseDateTime64BestEffort(?), toDate(?)        a time as text
  $1::uuid, CAST(? AS Int32)               the code's own cast is the type

and typed with the column's type in the tables the statement reads. A placeholder no rule types keeps a neutral value
and is listed in `untyped`, so a caller can say the value was not typed.

Values: `values(table, column, type)` (a caller's lookup: a value present in the sandbox's generated rows, or one of the
pulled distribution's common values) comes first, so the statement selects rows; otherwise a neutral value of the type.
Nothing here needs a database."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .engines.base import QUOTED

# one placeholder, any spelling; group names say which
PLACEHOLDER = re.compile(
    r"\{\s*(?P<chname>\w+)\s*:\s*(?P<chtype>[^{}]+?)\s*\}"    # ClickHouse {name:Type}, `{ name: Type }` too (CodeCop's own form)
    r"|@\{(?P<atb>\w+)\}"                                     # @{name}
    r"|\$\{(?P<dollarb>\w+)\}"                                # ${name}
    r"|(?:\$|(?<![\w?])\?)(?P<num>\d+)"                       # $1, and SQLite's numbered ?1
    r"|%\((?P<pyname>\w+)\)s"                                 # %(name)s
    r"|(?P<pys>%s)"                                           # %s
    r"|(?<![:\w.]):(?P<colon>[A-Za-z_]\w*)\b(?!:)"            # :name (not ::cast, not ClickHouse's typed subcolumn `col.:Int64`)
    r"|(?<![\w@])@(?P<at>[A-Za-z_]\w*)\b"                     # @name
    r"|(?P<q>(?<![\w?])\?(?![?|&\w-]))"                       # ? (not ?| ?& ?? jsonb operators)
)
IDENT = r"(?:`[^`]+`|\"[^\"]+\"|[A-Za-z_][\w$]*)"
QUALIFIED = rf"{IDENT}(?:\s*\.\s*{IDENT}){{0,2}}"
COMPARE_OPS = r"(?:=|==|<>|!=|<=|>=|<|>|\bNOT\s+LIKE\b|\bNOT\s+ILIKE\b|\bLIKE\b|\bILIKE\b|\bIS\s+DISTINCT\s+FROM\b)"
# `col <op> PH` ; `f(col) <op> PH` ; `col IN (PH` ; `col IN PH` ; `col BETWEEN PH` / `... AND PH` (handled apart)
LEFT_COMPARE = re.compile(rf"(?P<col>{QUALIFIED})\s*(?:\)\s*)*{COMPARE_OPS}\s*(?:\(\s*)*$", re.I)
SQLITE_IS = re.compile(rf"(?P<col>{QUALIFIED})\s+IS\s*$", re.I)
LEFT_FUNC_COMPARE = re.compile(rf"(?P<fn>\w+)\s*\(\s*(?P<col>{QUALIFIED})\s*(?:,[^()]*)?\)\s*{COMPARE_OPS}\s*$", re.I)
LEFT_IN = re.compile(rf"(?P<col>{QUALIFIED})\s*(?:\)\s*)?(?:NOT\s+)?(?:GLOBAL\s+)?IN\s*\(?(?:\s*[^()]*,)?\s*$", re.I)
# a list bound whole: `col IN ?`, `col IN :ids` (JPA / Hibernate), `col IN %s` (a tuple), `col IN $1`; and a named value
# alone in parentheses, `col IN (:ids)`, which the library expands to the list (JPA, Spring's NamedParameterJdbcTemplate,
# SQLAlchemy's expanding bindparam). PostgreSQL runs either as `= ANY(array)` (the same plan as the expanded IN list);
# ClickHouse as `IN {p:Array(T)}`
LEFT_BARE_IN = re.compile(r"\b(?P<not>NOT\s+)?(?:GLOBAL\s+)?IN\s*$", re.I)
LEFT_ONE_IN = re.compile(r"\b(?P<not>NOT\s+)?(?:GLOBAL\s+)?IN\s*\(\s*$", re.I)
LIST_ENGINES = ("postgres", "clickhouse")
LEFT_ANY = re.compile(rf"(?P<col>{QUALIFIED})\s*{COMPARE_OPS}\s*(?:ANY|ALL)\s*\(\s*$", re.I)
LEFT_BETWEEN = re.compile(rf"(?P<col>{QUALIFIED})\s+(?:NOT\s+)?BETWEEN\s+(?:(?:[^()]|\([^()]*\))+?\s+AND\s+)?$", re.I)
LEFT_HAS = re.compile(rf"\b(?P<fn>has|hasAny|hasAll|indexOf|arrayExists)\s*\(\s*(?P<col>{QUALIFIED})\s*,\s*$", re.I)
RIGHT_COMPARE = re.compile(rf"^\s*(?:\)\s*)*{COMPARE_OPS}\s*(?P<col>{QUALIFIED})", re.I)
RIGHT_COMPARE_OP = re.compile(rf"^\s*(?:\)\s*)*(?P<op>{COMPARE_OPS})", re.I)
LEFT_LIMIT = re.compile(r"\b(?P<kw>LIMIT|OFFSET|TOP|FETCH\s+FIRST|FETCH\s+NEXT)\s*(?:\(\s*)?(?:\S+\s*,\s*)?$", re.I)
LEFT_INTERVAL = re.compile(r"\b(?:INTERVAL\s*|to(?:Interval)\w*\s*\(\s*|\w*(?:add|sub|subtract)\w*\s*\(\s*[^,()]+,\s*)$", re.I)
LEFT_TIME_FN = re.compile(r"\b(?P<fn>to(?:DateTime|DateTime64|Date|Date32|StartOf\w+|UnixTimestamp\w*)|parseDateTime\w*|fromUnixTimestamp\w*|"
                          r"to_timestamp|to_date|date_trunc\s*\(\s*'[^']*'\s*,)\s*\(?\s*$", re.I)
# a type of several words first (`::double precision`, `::timestamp with time zone`): the shortest match stopped at its
# first word and left the rest in the statement (`CAST(... AS double) precision`)
CAST_AFTER = re.compile(r"^\s*::\s*(?P<t>(?:double\s+precision|timestamp(?:\s*\(\s*\d+\s*\))?\s+with(?:out)?\s+time\s+zone|"
                        r"time(?:\s*\(\s*\d+\s*\))?\s+with(?:out)?\s+time\s+zone|character\s+varying|bit\s+varying)"
                        r"(?:\(\s*\d+(?:\s*,\s*\d+)?\s*\))?(?:\[\])?|"
                        r"[A-Za-z_][\w ]*?(?:\(\s*\d+(?:\s*,\s*\d+)?\s*\))?(?:\[\])?)(?=[\s),;]|$)", re.I)
ALIAS_AFTER = re.compile(r"^\s*AS\s+(?P<a>[A-Za-z_]\w*)\s*,?", re.I)
CH_CAST_PAIR = re.compile(r"^\s*,\s*'(?P<t>[^']+)'\s*\)")
CH_TO_TYPE = re.compile(r"\b(?P<fn>toUUID|toUUIDOrNull|toUInt8|toUInt16|toUInt32|toUInt64|toInt8|toInt16|toInt32|toInt64|toFloat64|"
                        r"toDateTime64|toDateTime|toDate|toString|fromUnixTimestamp64Milli|fromUnixTimestamp64Micro|fromUnixTimestamp64Nano|"
                        r"fromUnixTimestamp)\s*\(\s*$", re.I)
CH_TO_TYPES = {"touuid": "String", "touuidornull": "String", "touint8": "UInt8", "touint16": "UInt16", "touint32": "UInt32",
               "touint64": "UInt64", "toint8": "Int8", "toint16": "Int16", "toint32": "Int32", "toint64": "Int64", "tofloat64": "Float64",
               "todatetime64": "String", "todatetime": "String", "todate": "String", "tostring": "String",
               "fromunixtimestamp64milli": "Int64", "fromunixtimestamp64micro": "Int64", "fromunixtimestamp64nano": "Int64",
               "fromunixtimestamp": "UInt32"}
ARRAY_ANY_ARG = re.compile(r"\b(?:arrayZip|arrayConcat|arrayIntersect|hasAll|hasAny)\s*\((?:[^()]|\([^()]*\))*$", re.I)
FROM_EPOCH = re.compile(r"\b(?P<fn>fromUnixTimestamp\w*)\s*\(\s*$", re.I)
ARRAY_FIRST = re.compile(r"\b(?:has|hasAny|hasAll|indexOf|arrayJoin|arrayZip|length|empty|notEmpty)\s*\(\s*$", re.I)
RIGHT_ARG = re.compile(rf"^\s*,\s*(?P<col>{QUALIFIED})\s*\)", re.I)
CAST_AROUND = re.compile(r"\bCAST\s*\(\s*$", re.I)
CAST_AS = re.compile(r"^\s*AS\s+(?P<t>[A-Za-z_][\w]*(?:\([^()]*(?:\([^()]*\)[^()]*)*\))?(?:\[\])?)\s*\)", re.I)
TABLE_REF = re.compile(rf"\b(?:FROM|JOIN|UPDATE|INTO|TABLE)\s+(?P<t>{QUALIFIED})(?:\s+(?:AS\s+)?(?!(?:WHERE|JOIN|LEFT|RIGHT|INNER|OUTER|"
                       rf"CROSS|FULL|ANY|ALL|SEMI|ANTI|ARRAY|GLOBAL|ASOF|PASTE|ON|USING|GROUP|ORDER|LIMIT|UNION|NATURAL|FINAL|PREWHERE|"
                       rf"SAMPLE|SET|VALUES|SELECT|WITH|SETTINGS|FORMAT|HAVING|WINDOW|RETURNING|OFFSET|FOR|LATERAL)\b)(?P<a>{IDENT}))?", re.I)
INSERT_COLUMNS = re.compile(rf"\bINSERT\s+INTO\s+(?:TABLE\s+)?(?P<t>{QUALIFIED})\s*\((?P<cols>[^()]*)\)\s*(?:SETTINGS\s+[^()]*?)?VALUES\s*\(", re.I)
SET_ASSIGN = re.compile(rf"(?P<col>{IDENT})\s*=\s*$", re.I)


def _bare(name: str) -> str:
    return re.sub(r'[`"\s]', "", name or "").split(".")[-1].lower()


def _base(t: str) -> str:
    """ClickHouse Nullable(X) / LowCardinality(X) -> X; PostgreSQL types lower-cased."""
    t = (t or "").strip()
    while True:
        m = re.fullmatch(r"(?:Nullable|LowCardinality|SimpleAggregateFunction\(\w+,)\s*\((.*)\)", t) or \
            re.fullmatch(r"(?:Nullable|LowCardinality)\((.*)\)", t)
        if not m:
            return t
        t = m.group(1).strip()


@dataclass
class Bound:
    """A statement with every placeholder written `{name:Type}`, the values, and what typed each."""
    sql: str
    params: dict
    types: dict = field(default_factory=dict)          # name -> type
    basis: dict = field(default_factory=dict)          # name -> "column table.col" | "cast" | "limit" | ... | "untyped"
    untyped: list = field(default_factory=list)        # names no rule typed
    columns: dict = field(default_factory=dict)        # name -> (table, column) it is compared with
    # name -> how the value is used: = <> < <= > >= like in "not in" lower upper (BETWEEN) limit offset interval set value
    # stand_in (nothing typed it); `through` names the function the value goes through (`col >= fromUnixTimestamp(?)`)
    ops: dict = field(default_factory=dict)
    through: dict = field(default_factory=dict)
    lists: list = field(default_factory=list)          # names bound as a whole list (`IN ?`, `IN (:ids)`): an array type

    def to_dict(self) -> dict:
        return {"sql": self.sql, "params": self.params, "types": self.types, "basis": self.basis, "untyped": self.untyped,
                "columns": {k: list(v) for k, v in self.columns.items()}, "ops": self.ops}


CH_PARAM_OR_QUOTED = re.compile(r"\{\s*\w+\s*:[^{}]+\}|" + QUOTED.pattern, re.S)


def _spans_outside_quotes(sql: str) -> list[tuple[int, int]]:
    """(start, end) of every stretch of `sql` outside strings, quoted names and comments."""
    out, pos = [], 0
    for m in CH_PARAM_OR_QUOTED.finditer(sql):
        if m.group(0).startswith(('"', "`", "{")):
            continue                    # a quoted name: placeholders never sit inside one, but its text is the statement's;
            #                             a ClickHouse `{name:DateTime64(6, 'UTC')}`: its type's quotes are not a string
        out.append((pos, m.start()))
        pos = m.end()
    out.append((pos, len(sql)))
    return out


def placeholders(sql: str, engine: str = "") -> list[re.Match]:
    """Every placeholder outside strings and comments, in order. `?` is left out when the statement also uses `$n` or
    named binds (it is then PostgreSQL's jsonb operator); `:name` when it follows `::`."""
    found: list[re.Match] = []
    for a, b in _spans_outside_quotes(sql):
        for m in PLACEHOLDER.finditer(sql, a, b):
            found.append(m)
    if engine == "sqlite":
        return found  # SQLite allows named, numbered and anonymous parameters in one statement.
    styles = {_kind(m) for m in found}
    # (`?` beside ClickHouse's own `{name:Type}` is a placeholder too: ClickHouse has no `?` operator)
    if styles & {"num", "pyname", "atb", "colon"} and "q" in styles:
        found = [m for m in found if _kind(m) != "q"]
    if "pys" in styles and "q" in styles:
        found = [m for m in found if _kind(m) != "q"]
    return found


def _kind(m: re.Match) -> str:
    """Which spelling a placeholder match is (its first group that matched)."""
    return next(k for k, v in m.groupdict().items() if v is not None)


def tables_of(sql: str) -> dict[str, str]:
    """alias (or table) -> table, both bare and lower case."""
    out: dict[str, str] = {}
    for m in TABLE_REF.finditer(sql):
        t = _bare(m.group("t"))
        if not t or t in ("select", "("):
            continue
        out.setdefault(t, t)
        if m.group("a"):
            out[_bare(m.group("a"))] = t
    return out


def _column_type(named: str, aliases: dict[str, str], columns: dict[str, dict[str, str]]) -> tuple[str, str, str] | None:
    """(table, column, type) for a column reference as the statement writes it, or None when no table it reads has it."""
    parts = [p for p in re.split(r"\s*\.\s*", re.sub(r'[`"]', "", named)) if p]
    if not parts:
        return None
    col = parts[-1].lower()
    tables = list(dict.fromkeys(aliases.values()))
    if len(parts) > 1:
        q = parts[-2].lower()
        t = aliases.get(q, q)
        typ = (columns.get(t) or {}).get(col)
        if typ:
            return t, col, typ
    found = [(t, col, (columns.get(t) or {})[col]) for t in tables if col in (columns.get(t) or {})]
    if not found:
        # a table the statement reads that no lookup has by its alias: any table with the column, one type only
        found = [(t, col, cols[col]) for t, cols in columns.items() if col in cols and t in tables]
    types = {_base(f[2]) for f in found}
    if len(types) == 1 and found:
        return found[0]
    return None         # the same name with different types in two tables and no qualifier says which: not typed


def _element(t: str) -> str:
    m = re.fullmatch(r"Array\((.*)\)", _base(t))
    if m:
        return m.group(1)
    if t.endswith("[]"):
        return t[:-2]
    return t


def _neutral(typ: str, engine: str, column: str = "", n: int = 1):
    """A value of the type that generated data can hold."""
    t = _base(typ)
    low = t.lower()
    if engine == "clickhouse":
        if low.startswith("array("):
            one = _neutral(_element(t), engine, column, n)
            return [] if one is None or _element(t).lower().startswith(("tuple(", "map(", "array(")) else [one]
        if low.startswith(("map(", "tuple(")):
            return None
        if low.startswith("uuid"):
            return f"00000000-0000-4000-8000-{n:012d}"
        if re.match(r"u?int\d*|float|decimal", low):
            return n
        if low.startswith("bool"):
            return True
        if low.startswith("datetime64") or low.startswith("datetime"):
            return "2026-01-01 00:00:00"
        if low.startswith("date"):
            return "2026-01-01"
        if low.startswith("enum"):
            m = re.search(r"'((?:[^'\\]|\\.)*)'", t)
            return m.group(1) if m else ""
        if low.startswith(("ipv4",)):
            return "10.0.0.1"
        if low.startswith(("ipv6",)):
            return "::1"
        if re.search(r"(?:^|_)(?:id|uuid|tenant|subscriber|org|organization|user|account|owner)(?:_id)?$", column or "", re.I):
            return f"00000000-0000-4000-8000-{n:012d}"
        return f"{column or 'v'}_{n}"
    if low.endswith("[]"):
        return "{" + str(_neutral(low[:-2], engine, column, n)) + "}"
    if low == "uuid":
        return f"00000000-0000-4000-8000-{n:012d}"
    if re.match(r"(?:small|big)?int|integer|numeric|decimal|real|double|float|serial", low):
        return n
    if low.startswith("bool"):
        return True
    if re.match(r"timestamp|date", low):
        return "2026-01-01 00:00:00" if low.startswith("timestamp") else "2026-01-01"
    if low.startswith("time"):
        return "00:00:00"
    if low.startswith("interval"):
        return "1 day"
    if low in ("json", "jsonb"):
        return "{}"
    if low == "inet" or low == "cidr":
        return "10.0.0.1"
    return f"{column or 'v'}_{n}"


def _count_type(engine: str) -> str:
    return "UInt64" if engine == "clickhouse" else "bigint"


def _time_type(engine: str) -> str:
    return "String" if engine == "clickhouse" else "text"


def _array_of(t: str, engine: str) -> str:
    return f"Array({_base(t)})" if engine == "clickhouse" else (t if t.endswith("[]") else f"{t}[]")


def _ch_param_type(t: str) -> str:
    """A type ClickHouse accepts for a query parameter: the column's own, LowCardinality left out."""
    t = re.sub(r"LowCardinality\((.*?)\)", r"\1", t)
    t = re.sub(r"SimpleAggregateFunction\(\w+,\s*(.*)\)", r"\1", t)
    return t.strip()


FLIP = {"<": ">", ">": "<", "<=": ">=", ">=": "<="}
# `col <op> fn(` : the value goes through a function (toUUID, fromUnixTimestamp64Milli, toDateTime) before the comparison
LEFT_COMPARE_THROUGH = re.compile(rf"(?P<col>{QUALIFIED})\s*(?:\)\s*)*(?P<op>{COMPARE_OPS})\s*(?P<fn>\w+)\s*\(\s*(?:\(\s*)*$", re.I)
OP_ONLY = re.compile(rf"(?P<op>{COMPARE_OPS})\s*(?:\w+\s*\(\s*)*(?:\(\s*)*$", re.I)


def _op_word(text: str) -> str:
    w = " ".join((text or "").lower().split())
    return {"==": "=", "is distinct from": "<>", "!=": "<>"}.get(w, w)


def bind(sql: str, engine: str, columns: dict[str, dict[str, str]], values=None, prefix: str = "p") -> Bound:
    """The statement with every placeholder typed (see the module text). `columns`: table -> {column: type}, bare lower-case
    names. `values(table, column, type) -> value | None`: a value the rows hold (optional)."""
    found = placeholders(sql, engine)
    aliases = tables_of(sql)
    insert = INSERT_COLUMNS.search(sql)
    insert_cols = [_bare(c) for c in insert.group("cols").split(",")] if insert else []
    insert_table = _bare(insert.group("t")) if insert else ""
    out: list[str] = []
    params: dict = {}
    b = Bound(sql="", params=params)
    last = 0
    named: dict[str, str] = {}          # the code's own name -> our name: one value per name
    positional = 0
    sqlite_slots = {}
    for i, m in enumerate(found):
        kind = _kind(m)
        own = m.group(kind) if kind not in ("q", "pys") else None
        before = sql[max(0, m.start() - 400):m.start()]
        after = sql[m.end():m.end() + 200]
        end = m.end()
        typ, basis, col_ref, as_list, op, through = "", "", None, False, "", ""
        if kind == "chname":
            # written back as `{name:Type}`, a type argument in double quotes (`DateTime(3, "UTC")`) in single ones
            own, typ, basis = m.group("chname"), m.group("chtype").strip().replace('"', "'"), "declared"
        if typ and (c := CH_TO_TYPE.search(before) or LEFT_TIME_FN.search(before)):
            through = c.group("fn").lower()     # a declared value the code turns into a time: its function, for its value
        cast = CAST_AFTER.match(after) if engine == "postgres" else None
        if not typ and cast:
            typ, basis = cast.group("t").strip(), "cast"
            end = m.end() + cast.end()
        if not typ and CAST_AROUND.search(before):
            c = CAST_AS.match(after)
            if c:
                typ, basis = c.group("t").strip(), "cast"
        if not typ and engine == "clickhouse" and (c := CH_CAST_PAIR.match(after)) and re.search(r"\bCAST\s*\(\s*$", before, re.I):
            typ, basis = c.group("t").strip(), "cast"         # CAST(?, 'Array(String)')
        if not typ and engine == "clickhouse" and (c := CH_TO_TYPE.search(before)):
            typ, basis = CH_TO_TYPES.get(c.group("fn").lower(), ""), "cast"
            if c.group("fn").lower().startswith("todate"):
                basis = "time_text"
            if c.group("fn").lower().startswith("touuid"):
                col_ref = ("", "uuid")
            through = c.group("fn").lower()
            if (lc := LEFT_COMPARE_THROUGH.search(before)) and (got := _column_type(lc.group("col"), aliases, columns)):
                col_ref, op = (got[0], got[1]), _op_word(lc.group("op"))      # `tenant = toUUID(?)`: the value is a tenant
        if not typ and engine == "clickhouse" and (c := ARRAY_FIRST.search(before)) and (r := RIGHT_ARG.match(after)):
            got = _column_type(r.group("col"), aliases, columns)
            if got:
                typ, basis, col_ref, as_list = _array_of(got[2], engine), f"column {got[0]}.{got[1]}", (got[0], got[1]), False
        if not typ and engine == "clickhouse" and (al := ALIAS_AFTER.match(after)):
            used = sql[m.end():]
            name_rx = re.escape(al.group("a"))
            if re.search(rf"(?:\bIN\s*\(?|\b(?:has|hasAny|hasAll|arrayZip|indexOf|arrayJoin|length|arrayMap|arrayFilter|arrayExists)\s*\([^()]*?)\s*\b{name_rx}\b", used, re.I):
                typ, basis = "Array(String)", "alias_use"
            else:
                u = re.search(rf"(?P<col>{QUALIFIED})\s*{COMPARE_OPS}\s*{name_rx}\b|\b{name_rx}\s*{COMPARE_OPS}\s*(?P<col2>{QUALIFIED})", used, re.I)
                if u:
                    got = _column_type(u.group("col") or u.group("col2"), aliases, columns)
                    if got:
                        typ, basis, col_ref = got[2], f"column {got[0]}.{got[1]}", (got[0], got[1])
        # SQLite uses IS with a bind for nullable equality. Keep the
        # original operator in SQL while sampling from the matching column.
        if engine == "sqlite" and (mm := SQLITE_IS.search(before)):
            if got := _column_type(mm.group("col"), aliases, columns):
                t, c, ct = got
                if not typ:
                    typ, basis = ct, f"column {t}.{c}"
                col_ref, op = (t, c), "="
        if not typ and (mm := LEFT_LIMIT.search(before)):
            typ, basis = _count_type(engine), "limit"
            op = "offset" if mm.group("kw").upper() == "OFFSET" else "limit"
        if not typ and LEFT_INTERVAL.search(before):
            typ, basis, op = ("UInt32" if engine == "clickhouse" else "integer"), "interval", "interval"
        if not typ and insert and insert.end() <= m.start():
            # INSERT INTO t (a, b) VALUES (?, ?): the n-th value goes to the n-th column
            idx = len([x for x in found if insert.end() <= x.start() < m.start()])
            if idx < len(insert_cols):
                got = (columns.get(insert_table) or {}).get(insert_cols[idx])
                if got:
                    typ, basis, col_ref, op = got, f"column {insert_table}.{insert_cols[idx]}", (insert_table, insert_cols[idx]), "set"
        if not typ:
            hit = None
            for rx, lst in ((LEFT_HAS, "element"), (LEFT_ANY, "element_any"), (LEFT_IN, "in"), (LEFT_BETWEEN, ""),
                            (LEFT_FUNC_COMPARE, "func"), (LEFT_COMPARE, "")):
                mm = rx.search(before)
                if mm and not re.fullmatch(r"(?i)and|or|not|where|on|when|then|else|select|null|true|false|case|having|prewhere|is",
                                           _bare(mm.group("col"))):
                    hit = (mm, lst)
                    break
            if hit is None and (mm := RIGHT_COMPARE.match(after)):
                hit = (mm, "right")
            if hit is None and (mm := SET_ASSIGN.search(before)) and re.search(r"\bSET\b", before, re.I):
                hit = (mm, "set")
            if hit:
                mm, lst = hit
                if lst in ("element", "element_any", "in"):
                    op = "not in" if lst == "in" and re.search(r"\bNOT\s+(?:GLOBAL\s+)?IN\s*\(?(?:\s*[^()]*,)?\s*$", before, re.I) else "in"
                elif lst == "set":
                    op = "set"
                elif lst == "right":
                    op = FLIP.get(_op_word(RIGHT_COMPARE_OP.match(after).group("op")), _op_word(RIGHT_COMPARE_OP.match(after).group("op")))
                elif mm.re is LEFT_BETWEEN:
                    op = "upper" if re.search(r"\bAND\s*$", before, re.I) else "lower"
                else:
                    op = _op_word((OP_ONLY.search(before) or re.match("(?P<op>)", "")).group("op")) or "="
                got = _column_type(mm.group("col"), aliases, columns)
                if got:
                    t, c, ct = got
                    col_ref = (t, c)
                    if lst == "func":
                        fn = mm.group("fn").lower()
                        if fn in ("tostring", "hex", "lowerutf8", "upperutf8") or (fn in ("lower", "upper") and engine == "clickhouse"
                                                                                    and not re.match(r"(?:Nullable\()?(?:LowCardinality\()?(?:String|FixedString)", ct)):
                            typ = "String" if engine == "clickhouse" else "text"     # toString(uuid_col) = ?: the value is text
                        elif fn in ("lower", "upper", "trim", "trimboth", "coalesce", "ifnull"):
                            typ = ct
                        elif fn in ("length", "count", "lengthutf8", "char_length"):
                            typ = _count_type(engine)
                        elif fn.startswith(("todate", "tostartof", "date_trunc", "date")):
                            typ = ("Date" if fn == "todate" else ct) if engine == "clickhouse" else ct
                        else:
                            typ = ct
                    elif lst == "element":
                        el = _element(ct)
                        typ = el if mm.group("fn").lower() in ("has", "indexof", "arrayexists") else ct
                    elif lst == "element_any":
                        typ = _array_of(ct, engine)
                    else:
                        typ = ct
                    basis = f"column {t}.{c}"
                    if lst == "in" and kind != "chname":
                        # `col IN ?` (ClickHouse binds a whole list) or `col IN (?)` / `col IN (?, ?)` (one value each)
                        as_list = engine == "clickhouse" and not re.search(r"\(\s*(?:[^()]*,)?\s*$", before)
        if not typ and engine == "clickhouse" and (ARRAY_ANY_ARG.search(before) or (ARRAY_FIRST.search(before) and not
                                                                                       re.match(r"\s*\)", after))):
            typ, basis = "Array(String)", "array_argument"      # arrayZip(?, ?), has(?, x), arrayJoin(?): a list
        if not typ and engine == "clickhouse" and (c := FROM_EPOCH.search(before)):
            typ, basis, through = "Int64", "cast", c.group("fn").lower()     # fromUnixTimestamp64Second(?): a number
        if not typ and (tf := LEFT_TIME_FN.search(before)):
            typ, basis = _time_type(engine), "time_text"
            through = through or tf.group("fn").lower()
        if not typ:
            basis = "untyped"
        if not op:
            # typed by a declaration or a cast: how it is used, and the column it is used with, still matter for its value
            for rx, kind_of_use in ((LEFT_BETWEEN, "between"), (LEFT_IN, "in"), (LEFT_COMPARE, "cmp"), (RIGHT_COMPARE, "right")):
                mm = rx.match(after) if kind_of_use == "right" else rx.search(before)
                if not mm or re.fullmatch(r"(?i)and|or|not|where|on|when|then|else|select|null|true|false|case|having|prewhere|is",
                                          _bare(mm.group("col"))):
                    continue
                if kind_of_use == "between":
                    op = "upper" if re.search(r"\bAND\s*$", before, re.I) else "lower"
                elif kind_of_use == "in":
                    op = "not in" if re.search(r"\bNOT\s+(?:GLOBAL\s+)?IN\b[^()]*\(?[^()]*$", before, re.I) else "in"
                elif kind_of_use == "right":
                    w = _op_word(RIGHT_COMPARE_OP.match(after).group("op"))
                    op = FLIP.get(w, w)
                else:
                    op = _op_word((OP_ONLY.search(before) or re.match("(?P<op>)", "")).group("op")) or "="
                if col_ref is None and (got := _column_type(mm.group("col"), aliases, columns)):
                    col_ref = (got[0], got[1])
                break
        list_in = None
        if engine in LIST_ENGINES and kind != "chname":
            list_in = LEFT_BARE_IN.search(before) or (
                kind == "colon" and re.match(r"\s*\)", after) and LEFT_ONE_IN.search(before)) or None
        if list_in is not None:
            as_list = True
            if op in ("", "=", "value", "stand_in"):
                op = "not in" if list_in.group("not") else "in"
        if not op and (oo := OP_ONLY.search(before)):
            op = _op_word(oo.group("op"))
        if not op:
            op = "stand_in" if basis == "untyped" else "value"
        # the name: the code's own name keeps one value for every use of it; positional ones get their index
        if engine == "sqlite" and kind in ("q", "num", "colon", "at"):
            # SQLite assigns ? to the next slot after the highest in use. ?N can
            # refer back to a slot introduced by a named or anonymous bind.
            if kind == "num" and m[0].startswith("?") and len(own) <= 9:
                slot = int(own)
            elif kind == "q":
                slot = positional + 1
            else:
                slot = sqlite_slots.setdefault(m[0], positional + 1)
            positional = max(positional, slot)
            key = f"#{slot}"
        elif kind in ("num",):
            key = f"${own}"
        elif kind in ("q", "pys"):
            positional += 1
            key = f"#{positional}"
        else:
            key = own or f"#{i}"
        name = named.get(key)
        if name is None:
            name = re.sub(r"\W", "_", own) if kind in ("chname", "pyname", "colon", "at", "atb", "dollarb") and own else f"{prefix}{len(named) + 1}"
            if name in params and key not in named:
                name = f"{name}_{len(named) + 1}"
            named[key] = name
        if typ:
            typ = _ch_param_type(typ) if engine == "clickhouse" else typ
            if as_list:
                typ = _array_of(typ, engine)
        else:
            typ = "String" if engine == "clickhouse" else "text"
            if as_list and list_in is not None:
                typ = _array_of(typ, engine)
            if name not in b.untyped:
                b.untyped.append(name)
        if list_in is not None and name not in b.lists:
            b.lists.append(name)
        if name not in params:
            value = None
            # a row's value only for an equality, IN or membership test: a range bound (`< $1` cutoff, BETWEEN) given the
            # middle row's value would select half the table or skew a retention delete
            ranged = bool(re.search(r"(?:<|>|<=|>=|\bBETWEEN\b(?:(?!\bAND\b).)*|\bBETWEEN\b.*\bAND)\s*(?:\(\s*)*$", before, re.I | re.S)) \
                and not re.search(r"(?:<>|!=)\s*$", before)
            if values is not None and col_ref is not None and not ranged:
                value = values(col_ref[0], col_ref[1], typ)
                if value is not None and as_list:
                    value = [value] if engine == "clickhouse" else "{" + str(value) + "}"
            if value is None:
                if basis == "limit":
                    value = 0 if re.search(r"OFFSET\s*$", before, re.I) else 100
                elif basis == "interval":
                    value = 1
                elif basis == "time_text":
                    value = "2026-01-01 00:00:00"
                else:
                    value = _neutral(typ, engine, "uuid" if through.startswith("touuid") else col_ref[1] if col_ref else name)
            params[name] = value
            b.types[name] = typ
            b.basis[name] = basis
            b.ops[name] = op
            if through:
                b.through[name] = through
            if col_ref:
                b.columns[name] = col_ref
        pre, close = sql[last:m.start()], ""
        if list_in is not None:
            paren = list_in.re is LEFT_ONE_IN
            if engine == "postgres":
                pre = re.sub(r"\b(?:NOT\s+)?(?:GLOBAL\s+)?IN\s*\(?\s*$", "<> ALL(" if list_in.group("not") else "= ANY(", pre, flags=re.I)
                close = "" if paren else ")"
            elif paren:
                pre = re.sub(r"\(\s*$", "", pre)
                end = m.end() + re.match(r"\s*\)", after).end()
        out.append(pre + "{" + f"{name}:{b.types.get(name, typ)}" + "}" + close)
        last = end
    out.append(sql[last:])
    b.sql = "".join(out)
    return b


def columns_from_definitions(definitions: list[dict]) -> dict[str, dict[str, str]]:
    """table -> {column: type} from CREATE TABLE texts (the sandbox's definitions)."""
    from .rank import _columns
    out: dict[str, dict[str, str]] = {}
    for d in definitions:
        got = _columns(d.get("create_sql") or "", d["name"])
        cols: dict[str, str] = {}
        for c, text in (got[1] if got else {}).items():
            words = text.split(None, 1)
            if len(words) < 2:
                continue
            t = re.split(r"\s+(?:NOT\s+NULL|NULL|DEFAULT|PRIMARY|REFERENCES|CODEC|COMMENT|MATERIALIZED|ALIAS|EPHEMERAL|TTL|"
                         r"CONSTRAINT|UNIQUE|CHECK|GENERATED|COLLATE)\b", words[1].rstrip(","), maxsplit=1, flags=re.I)[0].strip()
            cols[c.replace('"', "").replace("`", "").lower()] = t
        out.setdefault(_bare(d["name"]), {}).update(cols)
    return out


def columns_from_catalog(catalog: dict | None, engine: str) -> dict[str, dict[str, str]]:
    """table -> {column: type} from every pulled connection of the engine (db_catalog.json): every database counts."""
    out: dict[str, dict[str, str]] = {}
    for conn in ((catalog or {}).get("connections") or {}).values():
        if conn.get("engine") != engine:
            continue
        for t in conn.get("tables") or []:
            cols = {c["name"].lower(): c.get("type") or "" for c in t.get("columns") or [] if c.get("name")}
            out.setdefault(t["name"].lower(), {}).update({k: v for k, v in cols.items() if k not in out.get(t["name"].lower(), {})})
    return out


def columns_from_inventory(inventory: dict | None, engine: str) -> dict[str, dict[str, str]]:
    """table -> {column: type} from the repository's own definitions (migrations, DDL files, models)."""
    out: dict[str, dict[str, str]] = {}
    for t in (inventory or {}).get("tables") or []:
        name = _bare(t.get("name") or "")
        if not name or t.get("test_only"):
            continue
        is_ch = bool(t.get("engine"))
        if (engine == "clickhouse") != is_ch:
            continue
        for c in t.get("columns") or []:
            if c.get("name") and c.get("type"):
                out.setdefault(name, {}).setdefault(c["name"].lower(), c["type"])
    return out


def merged_columns(*sources: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
    """The first source that knows a table's column wins (pass the real catalog first)."""
    out: dict[str, dict[str, str]] = {}
    for src in sources:
        for t, cols in src.items():
            have = out.setdefault(t, {})
            for c, typ in cols.items():
                have.setdefault(c, typ)
    return out


def sandbox_values(sb, engine: str, cache: dict | None = None):
    """A `values` lookup for `bind` that reads a value the sandbox's generated rows hold: the column's value in the
    table's middle row, so an equality on it selects rows (never a real value: the sandbox holds generated data only).
    None when the table is empty or not built."""
    cache = {} if cache is None else cache

    def look(table: str, column: str, typ: str):
        key = (table, column)
        if key not in cache:
            try:
                if engine == "clickhouse":
                    q = ".".join(f"`{p}`" for p in table.split("."))
                    n = int((sb.rows(f"SELECT count() AS n FROM {q}") or [{"n": 0}])[0]["n"])
                    got = sb.rows(f"SELECT toString(`{column}`) AS v FROM {q} LIMIT 1 OFFSET {max(n // 2, 0)}") if n else []
                else:
                    q = ".".join(f'"{p}"' for p in table.split("."))
                    n = int((sb.rows(f"SELECT count(*) AS n FROM {q}") or [{"n": 0}])[0]["n"])
                    got = sb.rows(f'SELECT ("{column}")::text AS v FROM {q} WHERE "{column}" IS NOT NULL '
                                  f"OFFSET {max(n // 2, 0)} LIMIT 1") if n else []
                cache[key] = got[0]["v"] if got else None
            except Exception:  # noqa: BLE001 - no value: the neutral one is used
                cache[key] = None
        v = cache[key]
        if v is None:
            return None
        base = _base(typ).lower()
        if base.startswith("array(") or base.endswith("[]"):
            return None
        if re.match(r"u?int|float|decimal|(?:small|big)?int|integer|numeric|real|double", base) and re.fullmatch(r"-?\d+(\.\d+)?", str(v)):
            return float(v) if "." in str(v) else int(v)
        return v
    return look
