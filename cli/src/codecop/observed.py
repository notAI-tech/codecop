"""The statement production ran, as the baseline: for SQL that code assembles at run time. Local only: no database, no agent.

A pulled query log (`codecop db pull`) holds, per query shape, the server's normalized text: the statement as it ran with
every literal and parameter replaced by `?`. For a call site matched to such a shape (realdb/match.py), that text is
what the code really sends, and it is used as the baseline in four steps:

  1 · pick     the shapes tied to a call site, heaviest first: every shape with at least `shape_min_share` of the site's
               measured bytes, at most `max_shapes_per_site` (settings under `[dynamic]` in codecop.toml). The rest is counted.
  2 · fill     put back what the server wrote as `?`, from three sources in this order: the code's own text, aligned with
               the shape token by token (a literal such as 'UTC', a parameter such as {tenant:String}); the catalog (a `?`
               compared with a column takes that column's type and becomes a named parameter; LIMIT ? is a count); and,
               outside the filters only, a neutral value of the type the position needs (`neutral_values`). A `?` that
               none of them types stays open.
  3 · gate     the runnable text, normalized again by the matcher's own `shape`, must equal the observed shape. Nothing
               that fills a value can change the structure of the statement production ran. A candidate that fails the gate,
               or keeps an open value, is not benchmarked; the gate's output says why (`assembled_shape_rejected`).
  4 · values   each named parameter gets a value the sandbox data holds (catalog_profile.py builds that data); the existing
               fit (fidelity.py) then moves shares, gives the heavy run its own values and makes empty typical runs empty, so
               the typical run and the heavy run read and return like the shape's median and 99th-percentile run. A time is
               kept as where it falls in the run's window (`time`: start, end or middle, and its form); bench.anchor_times
               ends the window at the newest row the sandbox holds.

Typing a `?` (place_of): the column it is compared with, through a function whose result type is known (RETURNS) and
never through one whose is not; the function it is passed to (FUNCTION_ARGS: `toUUID(?)`, a time zone); a sibling
value (`coalesce(col, ?)`, the else of a multiIf); the alias it is compared with (`day IN ?` where `toDate(ts) AS day`);
a number column the statement itself reads as a time (epoch_units). What none of them types stays open, and the gate
refuses it.

Every candidate carries two labels. `sql_from`: where its SQL text comes from (`code`, `orm`, `query_log`,
`code_variants`, `agent`). `located`: where its place in code comes from (`exact`, `template`, `tag`, `part`, `likely`,
`none`; `site` for SQL written at the call site itself). Only `exact`, `template` and `tag` put a file and line on a
finding; `part` names the files whose text is inside the statement ("one of the places that build it"); `likely` is
only ever a list of possible places.

Pieces: a call site whose whole SQL is one piece of a longer statement gets that whole statement as its
candidate, located `part`. The cost is the statement's, never a piece's.

Production statements with no place in code are listed with their load and tables, and the `likely` matches
as possible places, never as a file and line.
"""

from __future__ import annotations

import difflib
import json
import re
from datetime import datetime, timedelta, timezone

from .agent import AgentError, UsageLimitError
from .realdb import match as match_mod
from .realdb.facts import production_resources

SCHEMA_VERSION = 1
DEFAULTS = {
    "shape_min_share": 0.05,        # a shape with at least this share of its call site's measured bytes becomes a candidate
    "max_shapes_per_site": 8,       # ... heaviest first, at most this many per call site
    "neutral_values": True,         # outside the filters, a `?` no source types gets a neutral value of the type its place needs
    "observed_for": "unresolved",   # unresolved: call sites the agent could not resolve (or never saw); all: every sure match
    "time_window_hours": 24,        # a time range compared with a parameter is given this many hours, ending now
    "unlocated_min_share": 0.0,     # production statements with no place in code: listed from this share of all bytes read
    "unlocated_max": 500,           # ... at most this many, heaviest first
    # a read with no place in code (or only a likely one) becomes a benchmark candidate too: on these engines (postgres,
    # all, none). ClickHouse's are built per scenario (scenario_bind, SB-001) and its tables can be large
    "unlocated_candidates": "postgres",
    "unlocated_candidate_min_share": 0.001,   # ... from this share of all bytes read
    "unlocated_candidates_max": 200,          # ... at most this many, heaviest first
}
TEXT_CUT_BEFORE_SETTING = 20_000     # the texts statement cut every text here before db_pull.text_max_chars existed
SQL_FROM = ("code", "orm", "query_log", "code_variants", "agent")
LOCATED = ("exact", "template", "tag", "part", "likely", "none", "site")
PLACES = ("exact", "template", "tag")         # the grades that may put a file and line on a finding
GATE_REASONS = ("shape_differs", "value_type_open", "identifier_masked", "external_data", "text_cut_at_limit", "no_text",
                "ambiguous_template", "table_not_in_catalog")
# why a pulled statement is not a candidate before the gate: candidates are reads only (a write changes the data the
# benchmark compares results on), and a statement that reads only the server's own catalog is tooling, not app load
NOT_CANDIDATE = ("not_a_read", "tooling")
WRITES_IN_WITH = re.compile(r"\b(?:insert\s+into|update\s+[\w.\"`]+(?:\s+(?:as\s+)?\w+)?\s+set|delete\s+from|merge\s+into)\b", re.I)
READ_FIRST_WORDS = ("select", "with", "(", "values", "table")
CATALOG_NAMES = ("one", "numbers", "tables", "columns", "parts", "query_log")      # ClickHouse system tables read unqualified


def is_read(text: str, kind: str | None = None) -> bool:
    """A statement that only reads: SELECT, or WITH ... SELECT whose CTEs change nothing. The pull's `kind` decides
    first when it says a write; the text decides the rest (a WITH can hold an INSERT, UPDATE or DELETE)."""
    k = (kind or "").strip().lower()
    if k and k not in ("select", "with"):
        return False
    body = re.sub(r"'(?:[^'\\]|\\.|'')*'", "''", re.sub(r"/\*.*?\*/|--[^\n]*", " ", text or "", flags=re.S)).strip().lower()
    first = re.match(r"\(|[a-z]+", body)
    if not first or first.group(0) not in READ_FIRST_WORDS:
        return False
    return not WRITES_IN_WITH.search(body)


def catalog_table(name: str, text: str = "") -> bool:
    """A table of the server's own catalog: ClickHouse system.*, PostgreSQL pg_* and information_schema.* (the log
    often names information_schema views unqualified in its table list: `columns`, so the text decides)."""
    n = (name or "").strip('`"').lower()
    short = n.rsplit(".", 1)[-1]
    if n.startswith(("system.", "information_schema.", "pg_catalog.")) or short.startswith("pg_") or n == "system":
        return True
    if text and re.search(r"\b(?:information_schema|pg_catalog)\s*\.\s*\"?" + re.escape(short) + r"\b", text, re.I):
        return True
    return short in CATALOG_NAMES and not text


def tables_of(text: str, listed: list[str] | None, engine: str) -> list[str]:
    """The tables a pulled statement reads, without database or quotes. The pull's list when it has one; else, for
    PostgreSQL (pg_stat_statements lists no tables), the statement parsed: every table it names that is not one of its
    own CTEs (a regex over FROM and JOIN also takes `EXTRACT(EPOCH FROM col)` and CTE names for tables). The matcher's
    FROM/JOIN reading when the text does not parse."""
    got = sorted(match_mod.short_tables(listed or []))
    if engine != "postgres" and (got or not text):
        return got or sorted(match_mod.tables_in(match_mod.shape(text)))
    if engine == "postgres" and text:
        # the matched row's list for PostgreSQL is the matcher's FROM/JOIN reading of the text, not the server's
        try:
            import sqlglot
            from sqlglot import exp
            tree = sqlglot.parse_one(text, read="postgres")
            ctes = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
            names = {t.name.lower() for t in tree.find_all(exp.Table) if t.name and t.name.lower() not in ctes}
            if names:
                return sorted(names)
        except Exception:     # a statement sqlglot can not read: the matcher's reading
            pass
    return got or sorted(match_mod.tables_in(match_mod.shape(text)))


def tooling(tables: list[str], text: str = "", user_tables: set[str] | None = None) -> bool:
    """A statement that reads the server's own catalog only (a schema browser, a migration tool, a monitoring query):
    tooling, not the application's load. A name the log lists that is not a catalog table counts as the application's
    only when it is a table of the pulled catalog (`user_tables`); a CTE's name is not."""
    named = [str(t).strip('`"').lower() for t in tables or [] if t]
    cat = {t for t in named if catalog_table(t, text)}
    if not cat:
        return False
    return all(t in cat or (user_tables is not None and t.rsplit(".", 1)[-1] not in user_tables) for t in named)


def settings_of(config: dict | None) -> dict:
    """The `[dynamic]` table of codecop.toml over the defaults. A value of the wrong kind is refused."""
    out = dict(DEFAULTS)
    for key, default in DEFAULTS.items():
        value = (config or {}).get(key)
        if value is None:
            continue
        if isinstance(default, bool):
            if not isinstance(value, bool):
                raise ValueError(f"dynamic.{key} must be true or false.")
        elif isinstance(default, str):
            allowed = ("postgres", "clickhouse", "all", "none") if key == "unlocated_candidates" else ("unresolved", "all")
            if value not in allowed:
                raise ValueError(f"dynamic.{key} must be one of {', '.join(allowed)}.")
        elif isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            raise ValueError(f"dynamic.{key} must be a number of zero or more.")
        elif isinstance(default, int) and not isinstance(value, int):
            raise ValueError(f"dynamic.{key} must be a whole number.")
        out[key] = value
    return out


# ---- the labels on every candidate ---------------------------------------------------------------------------------

def sql_from_of(cand: dict, site: dict | None) -> str:
    """Where a candidate's SQL text comes from. An observed statement says so itself; for the agent's candidates the call
    site decides: ORM calls are translated, fixed text is the code's, and run-time parts were written out by the agent."""
    if cand.get("sql_from") in SQL_FROM:
        return cand["sql_from"]
    s = site or cand.get("site") or {}
    if s.get("resolution") == "orm":
        return "orm"
    if s.get("resolution") in ("template", "unresolved", "parameter") or has_fragment(s.get("sql") or cand.get("original_sql") or ""):
        return "agent"
    return "code"


def located_of(cand: dict) -> str:
    """Where a candidate's place in code comes from. SQL written at its call site is located by construction (`site`)."""
    return cand["located"] if cand.get("located") in LOCATED else "site"


def has_fragment(sql: str) -> bool:
    return bool(re.search(r"«[^»]*»|…|\{\{.*?\}\}|\{%.*?%\}", sql or "", re.S))


# ---- tokens and alignment ------------------------------------------------------------------------------------------

TOKEN = re.compile(r"""
    (?P<ws>\s+)
  | (?P<comment>/\*.*?\*/|--[^\n]*)
  | (?P<str>'(?:[^'\\]|\\.|'')*')
  | (?P<frag>«[^»]*»|\{\{.*?\}\}|\{%.*?%\}|…)
  | (?P<param>\{\w+\s*:[^{}]*\}|%\(\w+\)s|%s|\$\d+|(?<![:\w]):[A-Za-z_]\w*)
  | (?P<qlist>\?\s*\.\.)
  | (?P<q>\?)
  | (?P<num>(?<![\w.])\d+(?:\.\d+)?(?:[eE][+-]?\d+)?(?![\w.]))
  | (?P<ident>`[^`]*`|"[^"]*"|[A-Za-z_][\w$]*)
  | (?P<op>::|<=|>=|<>|!~\*|!~|~\*|!=|&&|\|\||->>|\#>>|->|\#>|@>|<@|.)
""", re.S | re.X)
VALUE_KINDS = ("str", "num", "param", "q", "qlist")


MASKED = "¤"          # an identifier the server masked (normalizeQuery prints a long quoted name as `?`)


def tokens(sql: str) -> list[dict]:
    """The statement as tokens: {kind, text, key}. `key` is what alignment compares: every value is `?`, a run-time part
    is «», an identifier is compared without quotes or case, a masked identifier is ¤.

    `_CAST(?.., )`: the server logs a typed parameter ({name:Type}) as `_CAST(value, 'Type')`, which normalizeQuery turns
    into `_CAST(?..)`. It is one value, so it is one token (`cast`), and aligns with the code's {name:Type}."""
    out = []
    for m in TOKEN.finditer(sql or ""):
        kind = m.lastgroup
        if kind in ("ws", "comment"):
            continue
        text = m.group(0)
        key = "?" if kind in VALUE_KINDS else "«»" if kind == "frag" else text.strip('`"').lower() if kind == "ident" else text
        if kind == "ident" and text in ("`?`", '"?"'):
            key = MASKED
        out.append({"kind": kind, "text": text, "key": key})
    merged: list[dict] = []
    i = 0
    while i < len(out):
        t = out[i]
        if t["key"] == "_cast" and i + 1 < len(out) and out[i + 1]["text"] == "(":
            depth, j = 0, i + 1
            while j < len(out):
                depth += out[j]["text"] == "("
                depth -= out[j]["text"] == ")"
                if depth == 0:
                    break
                j += 1
            inner = out[i + 2:j]
            if j < len(out) and inner and all(x["kind"] in ("q", "qlist") or x["text"] in ("[", "]", ",") for x in inner):
                merged.append({"kind": "q", "text": "?", "key": "?", "cast": True, "list": any(x["text"] == "[" for x in inner)})
                i = j + 1
                continue
        merged.append(t)
        i += 1
    return merged


def align(observed: list[dict], code: list[dict], least: int = 1) -> dict[int, int]:
    """observed token index -> code token index, for the stretches where the two agree (difflib, no junk heuristic).
    A stretch shorter than `least` tokens is not trusted (pieces of a longer statement need several to be the piece)."""
    sm = difflib.SequenceMatcher(None, [t["key"] for t in observed], [t["key"] for t in code], autojunk=False)
    out = {}
    for a, b, n in sm.get_matching_blocks():
        if n >= least:
            for i in range(n):
                out[a + i] = b + i
    return out


# ---- typing a `?` from its place ------------------------------------------------------------------------------------

COMPARE = ("=", "==", "!=", "<>", "<", ">", "<=", ">=")
CLAUSES = ("select", "where", "prewhere", "having", "on", "using", "group", "order", "limit", "offset", "settings", "from", "join", "by")
FILTER_CLAUSES = ("where", "prewhere", "having", "on")
# function -> {argument position (0 based): type} for arguments that are values, not columns
FUNCTION_ARGS = {
    "substring": {1: "UInt64", 2: "UInt64"}, "substr": {1: "UInt64", 2: "UInt64"}, "left": {1: "UInt64"}, "right": {1: "UInt64"},
    "leftpad": {1: "UInt64", 2: "String"}, "rightpad": {1: "UInt64", 2: "String"}, "round": {1: "UInt8"}, "truncate": {1: "UInt8"},
    "jsonextractstring": {"*": "String"}, "jsonextractint": {"*": "String"}, "jsonextractfloat": {"*": "String"}, "jsonextractbool": {"*": "String"},
    "jsonextractraw": {"*": "String"}, "jsonextract": {"*": "String"}, "jsonhas": {"*": "String"}, "jsonextractkeys": {"*": "String"},
    "match": {1: "String"}, "like": {1: "String"}, "ilike": {1: "String"}, "extract": {1: "String"}, "extractall": {1: "String"},
    "replaceregexpall": {1: "String", 2: "String"}, "replaceregexpone": {1: "String", 2: "String"}, "replaceall": {1: "String", 2: "String"},
    "replaceone": {1: "String", 2: "String"}, "position": {1: "String"}, "positioncaseinsensitive": {1: "String"},
    "splitbychar": {0: "String"}, "splitbystring": {0: "String"}, "startswith": {1: "String"}, "endswith": {1: "String"},
    "totimezone": {1: "String"}, "formatdatetime": {1: "String", 2: "String"}, "todatetime": {0: "String", 1: "String"},
    "todatetime64": {0: "String", 1: "UInt8", 2: "String"}, "parsedatetime64besteffort": {0: "String", 1: "UInt8", 2: "String"},
    "parsedatetimebesteffort": {0: "String", 1: "String"}, "parsedatetime64besteffortornull": {0: "String", 1: "UInt8", 2: "String"},
    "todate": {0: "String", 1: "String"}, "tostartofinterval": {}, "adddays": {1: "Int64"}, "addhours": {1: "Int64"}, "addminutes": {1: "Int64"},
    "subtractdays": {1: "Int64"}, "subtracthours": {1: "Int64"}, "subtractminutes": {1: "Int64"}, "tointervalhour": {0: "Int64"},
    "tointervalday": {0: "Int64"}, "tointervalminute": {0: "Int64"}, "tointervalsecond": {0: "Int64"}, "quantile": {0: "Float64"},
    "arrayelement": {1: "Int64"}, "topk": {0: "UInt64"}, "multisearchany": {}, "concat": {"*": "String"}, "lower": {0: "String"},
    "upper": {0: "String"}, "has": {}, "hasany": {}, "ifnull": {}, "coalesce": {}, "if": {}, "multiif": {},
    "fromunixtimestamp64micro": {0: "Int64"}, "fromunixtimestamp64milli": {0: "Int64"}, "fromunixtimestamp64nano": {0: "Int64"},
    "fromunixtimestamp": {0: "UInt32"}, "intdiv": {1: "UInt64"}, "modulo": {1: "UInt64"}, "tostartofinterval_": {},
    "datediff": {0: "String"}, "date_diff": {0: "String"}, "datetrunc": {0: "String"}, "date_trunc": {0: "String"},
    # conversions of one value: the value's own type (`tenant = toUUID(?)`, `event_time >= toUInt64(?)`)
    "touuid": {0: "String"}, "touuidornull": {0: "String"}, "touuidorzero": {0: "String"}, "toipv4": {0: "String"}, "toipv6": {0: "String"},
    "touint8": {0: "UInt8"}, "touint16": {0: "UInt16"}, "touint32": {0: "UInt32"}, "touint64": {0: "UInt64"},
    "toint8": {0: "Int8"}, "toint16": {0: "Int16"}, "toint32": {0: "Int32"}, "toint64": {0: "Int64"},
    "tofloat32": {0: "Float32"}, "tofloat64": {0: "Float64"}, "tostring": {0: "String"}, "tofixedstring": {0: "String", 1: "UInt64"},
}
# The time zone argument of a time function. The log does not keep it (normalizeQuery prints every literal as `?`); it
# only says how the time is shown, so it is run as 'UTC' and said (`timezone` in runnable).
TIMEZONE = "Timezone"
for _fn, _at in (("fromunixtimestamp64milli", 1), ("fromunixtimestamp64micro", 1), ("fromunixtimestamp64nano", 1), ("totimezone", 1),
                 ("todatetime", 1), ("todatetime64", 2), ("parsedatetime64besteffort", 2), ("parsedatetime64besteffortornull", 2),
                 ("parsedatetimebesteffort", 1), ("todate", 1), ("formatdatetime", 2), ("tostartofday", 1), ("tostartofhour", 1),
                 ("tostartofmonth", 1), ("toyyyymm", 1), ("toyyyymmdd", 1)):
    FUNCTION_ARGS.setdefault(_fn, {})[_at] = TIMEZONE
# Functions whose value arguments share one type: a `?` among them takes the type of a sibling that has one
# (`coalesce(kind, ?)`, `ifNull(source, ?)`, `multiIf(a != '', concat('c:', a), ?)`). `if` and `multiIf` take it
# only in their value positions; a condition is not a value of that type.
SAME_TYPE_ARGS = ("coalesce", "ifnull", "nullif", "greatest", "least", "if", "multiif", "assumenotnull", "any", "anylast")
# what a function returns, for an expression's type (an alias compared with a value: `day IN ?` where `toDate(ts) AS day`)
RETURNS = {**dict.fromkeys(("concat", "concatws", "tostring", "lower", "upper", "lowerutf8", "upperutf8", "trim", "trimboth", "trimleft",
                            "trimright", "substring", "substr", "substringutf8", "replaceall", "replaceone", "replaceregexpall",
                            "replaceregexpone", "formatdatetime", "leftpad", "rightpad", "jsonextractstring", "jsonextractraw", "hex",
                            "base64encode", "domain", "domainwithoutwww", "path", "extract", "tostringcuttozero", "reverse"), "String"),
           **dict.fromkeys(("todate", "tostartofmonth", "tostartofweek", "tostartofyear", "tostartofquarter", "tomonday", "today",
                            "yesterday"), "Date"),
           **dict.fromkeys(("todatetime", "tostartofhour", "tostartofminute", "tostartofday", "tostartoffiveminutes", "now",
                            "fromunixtimestamp", "parsedatetimebesteffort", "parsedatetimebesteffortornull"), "DateTime"),
           **dict.fromkeys(("todatetime64", "fromunixtimestamp64milli", "fromunixtimestamp64micro", "fromunixtimestamp64nano",
                            "parsedatetime64besteffort", "parsedatetime64besteffortornull", "now64"), "DateTime64(6)"),
           **dict.fromkeys(("count", "uniq", "uniqexact", "uniqcombined", "length", "lengthutf8", "cityhash64", "siphash64",
                            "touint64", "tounixtimestamp64milli", "tounixtimestamp64micro"), "UInt64"),
           **dict.fromkeys(("toint64", "datediff", "date_diff"), "Int64"), **dict.fromkeys(("touint32", "tounixtimestamp", "toyyyymm",
                                                                                         "toyyyymmdd"), "UInt32"),
           **dict.fromkeys(("tofloat64", "avg", "sum"), "Float64"), "touuid": "UUID",
           **dict.fromkeys(("has", "hasany", "hasall", "empty", "notempty", "isnull", "isnotnull", "like", "ilike", "match",
                            "startswith", "endswith", "in", "notin"), "UInt8")}
RETURNS["jsontype"] = "Enum8('Null' = 0, 'String' = 34, 'Array' = 91, 'Object' = 123, 'Number' = 100, 'Bool' = 98)"
# functions whose result has the type of the column they wrap (`abs(delta) > ?`, `toLowCardinality(kind) = ?`)
TYPE_KEEPING = ("abs", "round", "floor", "ceil", "truncate", "negate", "tolowcardinality", "assumenotnull", "tonullable")
PASS_THROUGH = ("if", "multiif", "coalesce", "ifnull", "assumenotnull", "any", "anylast", "argmax", "argmin", "min", "max", "greatest",
                "least", "argmaxif", "argminif", "anyif", "minif", "maxif", "nullif", "tonullable")
EPOCH_FUNCTIONS = {"fromunixtimestamp64milli": "ms", "fromunixtimestamp64micro": "us", "fromunixtimestamp64nano": "ns",
                   "fromunixtimestamp": "s", "todatetime": "s"}
# a point in time stored as a number: `event_time_ms`, `created_at_ms`, `ts_us` (not `duration_ms`, which is a length)
EPOCH_SUFFIX = re.compile(r"(?:time|_at|^at|ts|timestamp|date|epoch)_(ms|millis|us|micros|ns|nanos)$", re.I)
# functions whose last argument is a type name (`JSONExtract(data, 'k', 'Nullable(Bool)')`): when the log joined their
# arguments into `?..` no neutral value can stand for the type, which decides what the call returns, so it stays open
TYPE_NAME_LAST = ("jsonextract", "jsonextractkeysandvalues")
DATETIME64_PARSERS = ("todatetime64", "parsedatetime64besteffort", "parsedatetime64besteffortornull", "todatetime64ornull")
NOT_FUNCTIONS = ("from", "join", "in", "as", "select", "where", "prewhere", "having", "and", "or", "not", "exists", "union", "all",
                 "on", "using", "with", "by", "values", "array", "tuple_")
BOOLEAN_BEFORE = ("and", "or", "not", "where", "prewhere", "having", "(")
BOOLEAN_AFTER = ("and", "or", ")", "group", "order", "limit", "settings", "union", "")
TIME_TYPE = re.compile(r"DateTime|Date")
NUMBER_TYPE = re.compile(r"U?Int\d+|Float\d+|Decimal|Bool")


def base_type(t: str) -> str:
    s = (t or "").strip()
    while True:
        m = re.match(r"^(?:Nullable|LowCardinality|SimpleAggregateFunction\(\w+,\s*)\((.*)\)$", s, re.S) or re.match(r"^SimpleAggregateFunction\(\w+,\s*(.*)\)$", s, re.S)
        if not m:
            return s
        s = m.group(1).strip()


def scalar_type(t: str) -> str:
    """The type a value compared with a column of type `t` is bound as: strings stay String, a LowCardinality or Nullable
    wrapper is dropped, a date or time becomes a String the server parses, an Array or Map compares with its element."""
    b = base_type(t)
    if b.startswith("Array("):
        return scalar_type(b[6:-1])
    if b.startswith("Map("):
        return "String"
    if TIME_TYPE.match(b) or b in ("UUID", "IPv4", "IPv6") or b.startswith(("FixedString", "Enum", "JSON", "Object")):
        return "String"
    if NUMBER_TYPE.match(b):
        return b if not b.startswith("Decimal") else "Float64"
    return "String"


def _call(tokens_: list[dict], i: int) -> tuple[str, int] | None:
    """For a token inside a function call's argument list: (function name, argument position), else None."""
    depth, position = 0, 0
    for j in range(i - 1, -1, -1):
        t = tokens_[j]["text"]
        if t == ")":
            depth += 1
        elif t == "(":
            if depth == 0:
                subquery = j + 1 < len(tokens_) and tokens_[j + 1]["key"] in ("select", "with")
                if j > 0 and tokens_[j - 1]["kind"] == "ident" and not subquery and tokens_[j - 1]["key"] not in NOT_FUNCTIONS:
                    return tokens_[j - 1]["key"], position
                return None
            depth -= 1
        elif t == "," and depth == 0:
            position += 1
    return None


def _enclosing(tokens_: list[dict], i: int) -> tuple[str, int, int] | None:
    """For a token inside a function call's argument list: (function name, argument position, index of its `(`)."""
    depth, position = 0, 0
    for j in range(i - 1, -1, -1):
        t = tokens_[j]["text"]
        if t == ")":
            depth += 1
        elif t == "(":
            if depth == 0:
                subquery = j + 1 < len(tokens_) and tokens_[j + 1]["key"] in ("select", "with")
                if j > 0 and tokens_[j - 1]["kind"] == "ident" and not subquery and tokens_[j - 1]["key"] not in NOT_FUNCTIONS:
                    return tokens_[j - 1]["key"], position, j
                return None
            depth -= 1
        elif t == "," and depth == 0:
            position += 1
    return None


def _arg_spans(tokens_: list[dict], open_at: int) -> list[tuple[int, int]]:
    """The arguments of the call whose `(` is at `open_at`, as [start, end) token spans."""
    spans, depth, start = [], 0, open_at + 1
    for j in range(open_at, len(tokens_)):
        t = tokens_[j]["text"]
        if t in ("(", "["):
            depth += 1
        elif t in (")", "]"):
            depth -= 1
            if depth == 0:
                spans.append((start, j))
                return [s for s in spans if s[1] > s[0]]
        elif t == "," and depth == 1:
            spans.append((start, j))
            start = j + 1
    return [s for s in spans if s[1] > s[0]]


def _value_positions(fn: str, n: int) -> set[int]:
    """The argument positions of a SAME_TYPE_ARGS function that are values of the shared type."""
    if fn == "if":
        return {1, 2}
    if fn == "multiif":
        return {k for k in range(n) if k % 2 == 1 or k == n - 1}
    return set(range(n))


def aliases_of(tokens_: list[dict]) -> dict[str, tuple[int, int]]:
    """alias -> the token span of the expression it names (`toDate(ts) AS day`), for every `expr AS name` of the
    statement. A CAST's `AS Type` and a WITH's `name AS (SELECT ...)` are not aliases."""
    out: dict[str, tuple[int, int]] = {}
    for k, t in enumerate(tokens_):
        if t["key"] != "as" or k + 1 >= len(tokens_) or tokens_[k + 1]["kind"] != "ident" or k == 0:
            continue
        around = _enclosing(tokens_, k)
        if around and around[0] == "cast":
            continue
        depth, start = 0, k
        for j in range(k - 1, -1, -1):
            x = tokens_[j]
            if x["text"] in (")", "]"):
                depth += 1
            elif x["text"] in ("(", "["):
                if depth == 0:
                    break
                depth -= 1
            elif depth == 0 and (x["text"] == "," or (x["kind"] == "ident" and x["key"] in ("select", "distinct", "with", "by", "where",
                                                                                              "prewhere", "having", "on"))):
                break
            start = j
        if start < k:
            out.setdefault(tokens_[k + 1]["key"], (start, k))
    return out


def expr_type(tokens_: list[dict], span: tuple[int, int], columns: dict[str, str], aliases: dict | None = None, depth: int = 0) -> str | None:
    """The ClickHouse type of the expression at `span`, when it is a column, a literal, an alias of a typeable expression,
    or a function whose result type is known (RETURNS) or follows its arguments (PASS_THROUGH). None otherwise."""
    a, b = span
    while b - a >= 2 and tokens_[a]["text"] == "(" and tokens_[b - 1]["text"] == ")" and _arg_spans(tokens_, a) == [(a + 1, b - 1)]:
        a, b = a + 1, b - 1
    if b <= a or depth > 6:
        return None
    if b - a >= 3 and tokens_[b - 2]["text"] == "::" and tokens_[b - 1]["kind"] == "ident":
        # `(state ->> 'k')::integer`: the cast says the type (a ClickHouse type name keeps its case)
        cast = tokens_[b - 1]["text"].strip('"')
        return cast if re.match(r"[A-Z]", cast) else pg_internal(cast)
    first = tokens_[a]
    if b - a == 1:
        if first["kind"] == "str":
            return "String"
        if first["kind"] == "num":
            return "Float64" if "." in first["text"] else "Int64"
        if first["kind"] == "ident":
            name = first["key"].rsplit(".", 1)[-1]
            if name in columns:
                return columns[name]
            if aliases and name in aliases and aliases[name] != span:
                return expr_type(tokens_, aliases[name], columns, aliases, depth + 1)
        return None
    if b - a == 3 and first["kind"] == "ident" and tokens_[a + 1]["text"] == "." and tokens_[a + 2]["kind"] == "ident":
        return columns.get(tokens_[a + 2]["key"])               # t.col
    if first["kind"] == "ident" and tokens_[a + 1]["text"] == "(" and tokens_[b - 1]["text"] == ")":
        spans = _arg_spans(tokens_, a + 1)
        if not spans or spans[-1][1] != b - 1:
            return None                                         # f(x) + g(y): more than one call
        fn = first["key"]
        if fn in RETURNS:
            return RETURNS[fn]
        if fn in PASS_THROUGH:
            positions = _value_positions(fn, len(spans)) if fn in ("if", "multiif") else {0} if fn.startswith(("argm", "any", "min", "max")) else set(range(len(spans)))
            for k in sorted(positions):
                if k < len(spans):
                    t = expr_type(tokens_, spans[k], columns, aliases, depth + 1)
                    if t:
                        return t
    return None


def epoch_units(tokens_: list[dict], columns: dict[str, str]) -> dict[str, str]:
    """Number columns the statement itself reads as a time, and the unit: column -> s, ms, us or ns.

    `fromUnixTimestamp64Milli(toInt64(e.event_time), 'UTC')` says event_time holds milliseconds since the epoch, so a
    range on it (`event_time >= toUInt64(?)`) is a time range and its values are times in milliseconds, not numbers. A
    name ending in _ms, _us or _ns says the same. Without either, a number column stays a number."""
    out: dict[str, str] = {}
    for k, t in enumerate(tokens_):
        unit = EPOCH_FUNCTIONS.get(t["key"]) if t["kind"] == "ident" else None
        if not unit or k + 1 >= len(tokens_) or tokens_[k + 1]["text"] != "(":
            continue
        spans = _arg_spans(tokens_, k + 1)
        if not spans:
            continue
        idents = [x["key"].rsplit(".", 1)[-1] for x in tokens_[spans[0][0]:spans[0][1]] if x["kind"] == "ident"]
        cols = [c for c in idents if c in columns and NUMBER_TYPE.match(base_type(columns[c]))]
        if len(cols) == 1 and all(x in cols or x in ("toint64", "touint64", "toint32", "touint32", "assumenotnull", "ifnull")
                                  or x not in columns for x in idents):
            out.setdefault(cols[0], unit)
    named = {x["key"].rsplit(".", 1)[-1] for x in tokens_ if x["kind"] == "ident"}
    for name, t in columns.items():
        m = EPOCH_SUFFIX.search(name)
        if m and name in named and NUMBER_TYPE.match(base_type(t)) and name not in out:
            out[name] = {"ms": "ms", "millis": "ms", "us": "us", "micros": "us", "ns": "ns", "nanos": "ns"}[m.group(1).lower()]
    return out


TIME_SHIFTS = ("adddays", "addhours", "addminutes", "addseconds", "addweeks", "addmonths", "subtractdays", "subtracthours", "subtractminutes",
               "subtractseconds", "subtractweeks", "subtractmonths", "date_add", "date_sub", "tostartofday", "tostartofhour", "tostartofminute")


def _bound_through(tokens_: list[dict], i: int, columns: dict[str, str]) -> tuple[str, str, str, str] | None:
    """`ts < addDays(parseDateTime64BestEffort(?), 1)`: the time column a value at i bounds through functions that shift
    or round a time: (column, operator, the outermost shifting function, column type), or None."""
    around = _enclosing(tokens_, i)
    shift = None
    while around:
        fn_at = around[2] - 1
        bound = _column_before(tokens_, fn_at) if fn_at > 0 else None
        if bound and bound[0] in columns and bound[1] in COMPARE and TIME_TYPE.match(base_type(columns[bound[0]])):
            return bound[0], bound[1], shift, base_type(columns[bound[0]])
        outer = _enclosing(tokens_, fn_at)
        if not outer or outer[0] not in TIME_SHIFTS or outer[1] != 0:
            return None
        shift, around = outer[0], outer
    return None


def _clause(tokens_: list[dict], i: int) -> str:
    """The clause a token sits in: the nearest clause word before it at its own depth or an outer one."""
    depth = 0
    for j in range(i - 1, -1, -1):
        t = tokens_[j]
        if t["text"] == ")":
            depth += 1
        elif t["text"] == "(":
            depth = max(depth - 1, 0)
        elif t["kind"] == "ident" and t["key"] in CLAUSES and depth == 0:
            return "group" if t["key"] == "by" and j and tokens_[j - 1]["key"] == "group" else "order" if t["key"] == "by" else t["key"]
    return "select"


def _column_before(tokens_: list[dict], i: int) -> tuple[str, str] | None:
    """`col <op> ?` or `col IN ?`: (column name, operator). The column may be qualified (`a.col`) or wrapped once
    (`lower(col) = ?`)."""
    j = i - 1
    if j < 0:
        return None
    op = tokens_[j]["text"].lower()
    if op in ("(", "[") and j > 0 and tokens_[j - 1]["key"] in ("in",):
        j, op = j - 1, "in"
    if op in ("in", "like", "ilike", "~", "~*", "!~", "!~*"):         # PostgreSQL's regular expression matches too
        if j > 0 and tokens_[j - 1]["key"] == "not":
            j -= 1
    elif op not in COMPARE:
        return None
    k = j - 1
    if k >= 0 and tokens_[k]["text"] == ")":            # lower(col) = ?
        depth = 0
        for m in range(k, -1, -1):
            if tokens_[m]["text"] == ")":
                depth += 1
            elif tokens_[m]["text"] == "(":
                depth -= 1
                if depth == 0:
                    inner = [t for t in tokens_[m + 1:k] if t["kind"] == "ident"]
                    return (inner[-1]["key"].rsplit(".", 1)[-1], op) if inner else None
        return None
    if k >= 0 and tokens_[k]["kind"] == "ident":
        name = tokens_[k]["key"]
        if k >= 2 and tokens_[k - 1]["text"] == ".":
            name = tokens_[k]["key"]
        return name.rsplit(".", 1)[-1], op
    return None


TIME_WRAPPERS = {"toyyyymm": ("UInt32", "%Y%m"), "toyyyymmdd": ("UInt32", "%Y%m%d"), "toyear": ("UInt16", "%Y"),
                 "todate": ("String", "%Y-%m-%d"), "tostartofday": ("String", "%Y-%m-%d 00:00:00"),
                 "tostartofhour": ("String", "%Y-%m-%d %H:00:00"), "tostartofmonth": ("String", "%Y-%m-01")}


def _wrapper_before(tokens_: list[dict], i: int) -> str | None:
    """`f(col) <op> ?` or `f(col) IN ?`: the function wrapping the column compared with the value at i, or None."""
    j = i - 1
    if j >= 1 and tokens_[j]["text"] in ("(", "[") and tokens_[j - 1]["key"] == "in":
        j -= 1
    if j < 1 or (tokens_[j]["text"].lower() not in COMPARE and tokens_[j]["key"] != "in"):
        return None
    if tokens_[j]["key"] == "in" and j >= 2 and tokens_[j - 1]["key"] == "not":
        j -= 1
    k = j - 1
    if tokens_[k]["text"] != ")":
        return None
    depth = 0
    for m in range(k, -1, -1):
        if tokens_[m]["text"] == ")":
            depth += 1
        elif tokens_[m]["text"] == "(":
            depth -= 1
            if depth == 0:
                return tokens_[m - 1]["key"] if m > 0 and tokens_[m - 1]["kind"] == "ident" else None
    return None


def _column_after(tokens_: list[dict], i: int) -> tuple[str, str] | None:
    """`? <op> col`."""
    if i + 2 < len(tokens_) and tokens_[i + 1]["text"] in COMPARE and tokens_[i + 2]["kind"] == "ident":
        k = i + 2
        while k + 2 < len(tokens_) and tokens_[k + 1]["text"] == ".":
            k += 2
        return tokens_[k]["key"].rsplit(".", 1)[-1], tokens_[i + 1]["text"]
    return None


def place_of(tokens_: list[dict], i: int, columns: dict[str, str], aliases: dict[str, tuple[int, int]] | None = None) -> dict:
    """What a `?` at token i is: {type, column, op, clause, filter, open}. `columns`: column name -> type, of the
    statement's tables (real catalog). `aliases`: aliases_of(tokens_), for a value compared with an alias."""
    if aliases is None:
        aliases = aliases_of(tokens_)
    clause = _clause(tokens_, i)
    # `list`: the value is a list of values for IN; a `?..` anywhere else stands for several arguments of a function
    prev_key = tokens_[i - 1]["key"] if i else ""
    in_list = prev_key == "in" or (prev_key in ("(", "[") and i >= 2 and tokens_[i - 2]["key"] == "in")
    out = {"clause": clause, "filter": clause in FILTER_CLAUSES, "column": None, "op": None, "type": None,
           "list": bool(tokens_[i].get("list")) or (tokens_[i]["kind"] == "qlist" and in_list)}
    prev = tokens_[i - 1]["key"] if i else ""
    if prev in ("limit", "offset") or (prev == "," and i >= 3 and tokens_[i - 2]["kind"] in VALUE_KINDS and tokens_[i - 3]["key"] == "limit"):
        out.update(type="UInt64", op="limit")
        return out
    if prev == "interval":
        out.update(type="UInt32", op="interval")
        return out
    found = _column_before(tokens_, i) or _column_after(tokens_, i)
    if found and found[0] in columns:
        out.update(column=found[0], op=found[1], type=scalar_type(columns[found[0]]))
        wrapper = _wrapper_before(tokens_, i)
        if wrapper in TIME_WRAPPERS:
            # `toYYYYMM(ts) = ?`: the value has the wrapper's type and is a time of the window, in the wrapper's form
            out.update(type=TIME_WRAPPERS[wrapper][0], wrapper=wrapper, column_type=base_type(columns[found[0]]))
        elif wrapper:
            out["wrapper"] = wrapper
            if wrapper in RETURNS:
                # `JSONType(data, 'k') = ?`, `length(name) > ?`: the value has the function's type, not the column's
                out.update(type=scalar_type(RETURNS[wrapper]), value_type=base_type(RETURNS[wrapper]))
            elif wrapper not in PASS_THROUGH and wrapper not in TYPE_KEEPING:
                # a function nothing says the result type of: the column's type would be a guess, so the value stays open
                out.update(type=None, open=True)
                return out
        if found[1] in ("in", "not in"):
            out["list"] = True
        return out
    if found and found[0] in aliases:
        # `day IN ?` where `toDate(ts) AS day`: the value has the type of the expression the alias names
        named = expr_type(tokens_, aliases[found[0]], columns, aliases)
        if named:
            out.update(op=found[1], type=scalar_type(named), alias=found[0], alias_type=base_type(named))
            if found[1] in ("in", "not in"):
                out["list"] = True
            wrapper = _wrapper_before(tokens_, i)
            if wrapper in TIME_WRAPPERS:
                out.update(type=TIME_WRAPPERS[wrapper][0], wrapper=wrapper, column_type=base_type(named))
            elif wrapper in RETURNS:
                out.update(wrapper=wrapper, type=scalar_type(RETURNS[wrapper]), value_type=base_type(RETURNS[wrapper]), alias_type=None)
            elif wrapper and wrapper not in PASS_THROUGH and wrapper not in TYPE_KEEPING:
                out.update(type=None, open=True)
            return out
    around = _enclosing(tokens_, i)
    if around and around[0] in SAME_TYPE_ARGS:
        # `coalesce(kind, ?)`, `multiIf(..., concat('c:', id), ?)`: the type of a sibling value
        spans = _arg_spans(tokens_, around[2])
        positions = _value_positions(around[0], len(spans))
        if around[1] in positions:
            for k in sorted(positions - {around[1]}):
                sibling = expr_type(tokens_, spans[k], columns, aliases) if k < len(spans) else None
                if sibling:
                    out.update(type=scalar_type(sibling), op=f"{around[0]}()", function=around[0], argument=around[1], sibling_type=base_type(sibling))
                    return out
    nxt = tokens_[i + 1]["key"] if i + 1 < len(tokens_) else ""
    if out["filter"] and ((prev in COMPARE and i >= 2 and tokens_[i - 2]["kind"] in ("q", "qlist"))
                          or (nxt in COMPARE and i + 2 < len(tokens_) and tokens_[i + 2]["kind"] in ("q", "qlist"))):
        # `(? = ? OR ...)`: two values the code binds and compares, a switch: both sides get the same value
        out.update(type="String", op="flag_compare")
        return out
    call = _call(tokens_, i)
    if call and (FUNCTION_ARGS.get(call[0]) or {}).get(call[1]) or (call and (FUNCTION_ARGS.get(call[0]) or {}).get("*")):
        known = FUNCTION_ARGS[call[0]]
        out.update(type=known.get(call[1]) or known.get("*"), op=f"{call[0]}()", function=call[0], argument=call[1])
        # `ts >= fromUnixTimestamp64Micro(?)`: the value is a bound of a time range on the column before the function
        if call[1] == 0:
            k = i - 1
            while k > 0 and tokens_[k]["text"] != "(":
                k -= 1
            bound = _column_before(tokens_, k - 1) if k > 0 else None
            if bound and bound[0] in columns and bound[1] in COMPARE:
                out.update(column=bound[0], bound=bound[1], column_type=base_type(columns[bound[0]]))
            elif bound and bound[0] in aliases and bound[1] in COMPARE:
                # `HAVING event_time >= fromUnixTimestamp64Milli(?)` where `argMax(time, _version) AS event_time`
                named = expr_type(tokens_, aliases[bound[0]], columns, aliases)
                if named and TIME_TYPE.match(base_type(named)):
                    out.update(bound=bound[1], alias=bound[0], alias_type=base_type(named))
        return out
    if out["filter"] and call is None and prev in BOOLEAN_BEFORE and nxt in BOOLEAN_AFTER:
        # `WHERE tenant_id = ? AND ? AND ...`: a condition the code binds as a value (a flag)
        out.update(type="Bool", op="flag")
        return out
    if prev == "[" and i >= 2 and tokens_[i - 2]["kind"] == "ident" and tokens_[i - 2]["key"] != "in":
        col = tokens_[i - 2]["key"].rsplit(".", 1)[-1]
        t = base_type(columns.get(col, ""))
        out.update(type="String" if t.startswith("Map(") or not t else "UInt64", op="index")
        return out
    call = _call(tokens_, i)
    if call:
        fn, position = call
        known = FUNCTION_ARGS.get(fn)
        if known:
            t = known.get(position) or known.get("*")
            if t:
                out.update(type=t, op=f"{fn}()")
                return out
    nxt = tokens_[i + 1]["text"] if i + 1 < len(tokens_) else ""
    if prev in ("+", "-", "*", "/", "%") or nxt in ("+", "*", "/", "%"):
        out.update(type="Float64", op="arithmetic")
        return out
    if clause == "settings" and i >= 2 and prev == "=":
        out.update(type="setting", op="setting", setting=tokens_[i - 2]["key"])
        return out
    out["open"] = True
    return out


NEUTRAL = {"String": "''", "UInt64": "1", "UInt32": "1", "UInt8": "1", "Int64": "1", "Float64": "1", TIMEZONE: "'UTC'"}


def neutral(type_: str, engine: str = "clickhouse") -> str:
    """A value that decides nothing about which rows are read: for a value outside the filters. PostgreSQL parses a
    text literal into the type its place needs, so the text must be of that type's form (a UUID, a time)."""
    if engine == "postgres" and type_ in PG_NEUTRAL:
        return PG_NEUTRAL[type_]
    return NEUTRAL.get(type_, "1" if NUMBER_TYPE.match(type_ or "") else "''")


# ---- PostgreSQL: pg_stat_statements writes every constant and parameter as $n; types are the catalog's own ---------
#
# The typing above speaks ClickHouse's type names. A PostgreSQL column type is read into that vocabulary (pg_internal)
# so the same rules type a `$n`; the placeholder the benchmark binds carries the PostgreSQL type (the compared column's
# own type where there is one), which engines.postgres.render_params casts the chosen value to.

PG_NEUTRAL = {"UUID": "'00000000-0000-0000-0000-000000000000'", "DateTime64(6)": "'2000-01-01 00:00:00'",
              "DateTime": "'2000-01-01 00:00:00'", "Date": "'2000-01-01'", "Bool": "true"}
PG_OF = {"String": "text", "UInt64": "bigint", "Int64": "bigint", "UInt32": "bigint", "Int32": "integer", "UInt16": "integer",
         "Int16": "smallint", "UInt8": "smallint", "Int8": "smallint", "Float64": "double precision", "Float32": "real",
         "Bool": "boolean", "UUID": "uuid", "Date": "date", "DateTime": "timestamp", "DateTime64(6)": "timestamp"}
PG_JSON_OPS = ("->>", "->", "#>>", "#>")


def _json_minus(obs: list[dict], i: int, pg_columns: dict[str, str]) -> bool:
    """`col - $3 - $4` where col is a json/jsonb column: walk back over `- <value>` to the column."""
    j = i - 1
    while j >= 1 and obs[j]["text"] == "-" and obs[j - 1]["kind"] in ("q", "str", "num"):
        j -= 2
    if j < 1 or obs[j]["text"] != "-" or obs[j - 1]["kind"] != "ident":
        return False
    return re.match(r"jsonb?$", (pg_columns.get(obs[j - 1]["key"].rsplit(".", 1)[-1]) or "").strip(), re.I) is not None


def pg_internal(pg_type: str) -> str:
    """A PostgreSQL column type in the vocabulary the typing rules use: uuid -> UUID, timestamptz -> DateTime64(6),
    integer -> Int32, text[] -> Array(String). What none of them names is text (String)."""
    s = re.sub(r"\s+", " ", (pg_type or "").strip().lower().strip('"'))
    if s.endswith("[]"):
        return f"Array({pg_internal(s[:-2])})"
    base = re.sub(r"\(.*?\)", "", s).strip()
    base = base.rsplit(".", 1)[-1]
    if base == "uuid":
        return "UUID"
    if base.startswith("timestamp") or base in ("timestamptz",):
        return "DateTime64(6)"
    if base == "date":
        return "Date"
    if base in ("bigint", "int8", "bigserial", "serial8"):
        return "Int64"
    if base in ("integer", "int", "int4", "serial", "serial4"):
        return "Int32"
    if base in ("smallint", "int2", "smallserial"):
        return "Int16"
    if base in ("numeric", "decimal", "real", "double precision", "float4", "float8", "money"):
        return "Float64"
    if base in ("boolean", "bool"):
        return "Bool"
    return "String"


def pg_bind_type(type_: str, place: dict, pg_columns: dict[str, str]) -> str:
    """The PostgreSQL type a `$n` is bound as: the compared column's own type (a value compared with a uuid column is a
    uuid) unless a function wraps the column or the value is a list; else the type the rules found, by its PostgreSQL name."""
    col = place.get("column")
    if col and col in pg_columns and not place.get("wrapper") and place.get("op") not in ("limit", "interval") \
            and not pg_columns[col].strip().endswith("[]"):
        return pg_one_word(pg_columns[col])
    if place.get("cast"):
        return pg_one_word(place["cast"])
    return pg_one_word(PG_OF.get(type_, "text"))


PG_ONE_WORD = {"timestamp with time zone": "timestamptz", "timestamp without time zone": "timestamp", "time with time zone": "timetz",
               "time without time zone": "time", "double precision": "float8", "character varying": "varchar", "character": "bpchar",
               "bit varying": "varbit"}


def pg_one_word(pg_type: str) -> str:
    """A PostgreSQL type as one word, without a length (`character varying(255)` -> varchar, `timestamp with time zone` ->
    timestamptz): the parameter form {name:type} must survive tools that read a type up to its first space or bracket,
    and a cast to the bare type compares the same."""
    bare = re.sub(r"\s+", " ", re.sub(r"\(.*?\)", "", (pg_type or "").strip())).strip()
    low = bare.lower()
    if low in PG_ONE_WORD:
        return PG_ONE_WORD[low]
    return "text" if " " in bare or not bare else bare      # a user type keeps its case ("StatusKind")


# ---- one shape made runnable ----------------------------------------------------------------------------------------

def strip_databases(text: str, databases: set[str]) -> str:
    """The statement without database prefixes (`db.table` -> `table`): the sandbox has one database, and a database
    name never leaves the machine."""
    for d in sorted((d for d in databases if d and d.lower() not in ("system", "information_schema")), key=len, reverse=True):
        text = re.sub(r"(?<![\w.`])`?" + re.escape(d) + r"`?\.(?=`?[A-Za-z_])", "", text)
    return text


def _ident(name: str, used: set[str]) -> str:
    base = re.sub(r"\W+", "_", name).strip("_").lower() or "p"
    base = base if re.match(r"[a-z_]", base) else f"p_{base}"
    out, n = base, 2
    while out in used:
        out, n = f"{base}_{n}", n + 1
    used.add(out)
    return out


def runnable(observed_text: str, code_sqls: list[str], columns: dict[str, str], *, neutral_values: bool = True,
             least: int = 1, engine: str = "clickhouse", window_hours: float = 24) -> dict:
    """The observed statement with every `?` filled: {sql, params: {name: {type, column, op, source, clause, value?}},
    filled: {code, catalog, neutral, open}, open: [...], fragments: [{marker, text}]}.

    `code_sqls`: the call site's SQL (or, for a statement assembled from pieces, each piece's), aligned with the
    statement to put the code's own literals and parameters back. Parameters keep the code's names where it has them.

    PostgreSQL (`engine`): pg_stat_statements writes every constant and parameter as `$n`; each is a `?` here. `columns`
    are the catalog's PostgreSQL types; a `$n::type` takes the cast's type; a value after a JSON operator (`->> $1`) is a
    key nothing types inside a filter (open). The placeholders carry PostgreSQL types (pg_bind_type)."""
    pg = engine == "postgres"
    pg_columns = {**columns, **{k.lower(): v for k, v in columns.items()}} if pg else {}   # a quoted "roleId" is compared as roleid
    real_name = {k.lower(): k for k in columns} if pg else {}
    if pg:
        columns = {k: pg_internal(v) for k, v in pg_columns.items()}
    obs = tokens(observed_text)
    if pg:
        obs = [{**t, "kind": "q"} if t["kind"] == "param" and re.fullmatch(r"\$\d+", t["text"]) else t for t in obs]
    maps = []
    code_tokens = [tokens(sql) for sql in code_sqls]
    for ct in code_tokens:
        maps.append(align(obs, ct, least))
    used: set[str] = set()
    out_tokens: list[str] = []
    params: dict[str, dict] = {}
    filled = {"code": 0, "catalog": 0, "neutral": 0, "open": 0}
    open_: list[dict] = []
    def code_at(i: int) -> dict | None:
        """The code's token at observed position i: aligned, or between two aligned neighbours (a masked identifier)."""
        for ct, mp in zip(code_tokens, maps):
            if i in mp:
                return ct[mp[i]]
            if i - 1 in mp and i + 1 in mp and mp[i + 1] - mp[i - 1] == 2:
                return ct[mp[i - 1] + 1]
        return None

    drop_settings = False
    aliases = aliases_of(obs)
    epochs = epoch_units(obs, columns)
    zones = 0
    interval_guess = 0
    for i, t in enumerate(obs):
        if t["key"] == MASKED:
            code_tok = code_at(i)
            if code_tok is not None and code_tok["kind"] == "ident":
                out_tokens.append(code_tok["text"])
                filled["code"] += 1
            elif _clause(obs, i) == "settings":
                # a trailing SETTINGS clause whose names the server masked: left out (the matcher's shape leaves it out too)
                drop_settings = True
                out_tokens.append(t["text"])
            else:
                out_tokens.append(t["text"])
                filled["open"] += 1
                open_.append({"at": i, "clause": _clause(obs, i), "near": " ".join(x["text"] for x in obs[max(i - 4, 0):i + 2])[:120],
                              "identifier": True})
            continue
        if t["kind"] not in ("q", "qlist"):
            out_tokens.append(t["text"])
            continue
        code_tok = code_at(i)
        place = place_of(obs, i, columns, aliases)
        if pg and i + 2 < len(obs) and obs[i + 1]["text"] == "::" and obs[i + 2]["kind"] == "ident":
            # `$4::uuid`: the statement itself says the type
            cast = obs[i + 2]["text"].strip('"')
            place["cast"] = cast
            if not place.get("column") or place.get("open"):
                place.update(type=scalar_type(pg_internal(cast)), value_type=pg_internal(cast), op=place.get("op") or "cast", open=False)
        elif pg and _json_minus(obs, i, pg_columns):
            # `payload - $3 - $4`: keys removed from a JSON object, not numbers subtracted
            place.update(type="String", op="json_key", column=None, open=bool(place.get("filter")))
        elif pg and i and obs[i - 1]["text"] in PG_JSON_OPS:
            # `data ->> $1`: a key of a JSON value; in a filter it decides which rows match and nothing tells which key
            place.update(type="String", op="json_key", column=None, open=bool(place.get("filter")))
            if place["open"] and not (code_tok is not None and code_tok["kind"] in ("str", "num")):
                filled["open"] += 1
                open_.append({"at": i, "clause": place["clause"], "near": " ".join(x["text"] for x in obs[max(i - 4, 0):i + 2])[:120]})
                out_tokens.append("?")
                continue
        if pg and (place.get("function") in ("date_trunc", "datetrunc") or (_call(obs, i) or ("", -1))[0] in ("date_trunc", "date_part")) \
                and (_call(obs, i) or ("", -1))[1] == 0 and not (code_tok is not None and code_tok["kind"] in ("str", "num")):
            # `date_trunc($1, ts)`: a unit, not text; the log keeps none
            out_tokens.append("'day'")
            filled["neutral"] += 1
            continue
        if pg and place.get("op") == "interval" and not (code_tok is not None and code_tok["kind"] in ("str", "num")):
            # `interval $1`: PostgreSQL takes a literal after INTERVAL, never a parameter; the log keeps none, so the run's
            # window (time_window_hours) stands for it
            out_tokens.append(f"'{window_hours:g} hours'")
            filled["neutral"] += 1
            interval_guess += 1
            continue
        if pg and place.get("cast") and re.match(r"jsonb?$", place["cast"], re.I) and not place.get("filter") \
                and not (code_tok is not None and code_tok["kind"] in ("str", "num")):
            out_tokens.append("'null'")             # `$6::jsonb` outside the filters: a JSON value ('' is not one)
            filled["neutral"] += 1
            continue
        if place.get("type") == TIMEZONE and not (code_tok is not None and code_tok["kind"] in ("str", "param")):
            # a time function's zone: the log keeps no literal; it changes how a time is read, not which column
            out_tokens.append("'UTC'")
            filled["neutral"] += 1
            zones += 1
            continue
        if t["kind"] == "qlist" and not place.get("list") and not t.get("cast"):
            # `f(?..)`: normalizeQuery printed several arguments as one (`toDateTime64(?, 3)` -> `toDateTime64(?..)`). Only the
            # code knows how many there were and what they are.
            items = _code_values(code_tokens, maps, i)
            call = _call(obs, i)
            if not items and neutral_values and not place.get("filter") and call and FUNCTION_ARGS.get(call[0]) and call[0] not in TYPE_NAME_LAST:
                # outside the filters, in a function whose arguments are known: the two values `?..` stands for at least
                known = FUNCTION_ARGS[call[0]]
                out_tokens.append(", ".join(neutral(known.get(call[1] + k) or known.get("*") or "String") for k in range(2)))
                filled["neutral"] += 2
                continue
            precision = re.match(r"DateTime64\((\d+)", place.get("column_type") or "")
            if not items and call and call[0] in DATETIME64_PARSERS and call[1] == 0 and place.get("bound") and precision:
                # `ts >= toDateTime64(?..)`: a time bound of a DateTime64(p) column; the second argument is its precision
                name = _ident(f"p_{place['column']}", used)
                params[name] = {"type": "String", "column": place["column"], "op": f"{call[0]}()", "source": "catalog", "clause": place["clause"],
                                "filter": place.get("filter", False), "function": call[0], "bound": place["bound"], "column_type": place["column_type"]}
                out_tokens.append("{" + f"{name}:String" + "}, " + precision.group(1))
                filled["catalog"] += 2
                continue
            through = _bound_through(obs, i, columns) if not items and call and call[0] in DATETIME64_PARSERS and call[1] == 0 else None
            if through:
                # `ts < addDays(parseDateTime64BestEffort(?..), ?)`: a time the code passes and shifts before it bounds ts.
                # The arguments normalizeQuery joined are the text, the precision of ts and a time zone (any count of
                # literals prints as `?..`, so the gate still holds); the time is the window's start, shifted by the code
                column, op_, fn_, col_type = through
                digits = re.match(r"DateTime64\((\d+)", col_type)
                name = _ident(f"p_{column}", used)
                params[name] = {"type": "String", "column": column, "op": f"{call[0]}()", "source": "catalog", "clause": place["clause"],
                                "filter": place.get("filter", False), "function": call[0], "column_type": col_type,
                                **({"through": fn_} if fn_ else {"bound": op_})}
                out_tokens.append("{" + f"{name}:String" + "}, " + (digits.group(1) if digits else "6") + ", 'UTC'")
                filled["catalog"] += 1
                filled["neutral"] += 2
                continue
            if not items and neutral_values and not place.get("filter") and call and call[0] in ("if", "multiif"):
                # outside the filters, the last values of if/multiIf (`multiIf(c, 'a', 'b')` -> `multiIf(c, ?..)`): two
                # values of the type their sibling has, else text
                out_tokens.append(", ".join(neutral(place.get("type") or "String") for _ in range(2)))
                filled["neutral"] += 2
                continue
            if not items:
                filled["open"] += 1
                open_.append({"at": i, "clause": place["clause"], "near": " ".join(x["text"] for x in obs[max(i - 4, 0):i + 2])[:120],
                              "collapsed": True})
                out_tokens.append("?")
                continue
            texts = []
            for k, tok in enumerate(items):
                if tok["kind"] in ("str", "num"):
                    texts.append(tok["text"])
                    filled["code"] += 1
                    continue
                m = re.match(r"\{(\w+)\s*:\s*([^{}]*)\}", tok["text"])
                known = (FUNCTION_ARGS.get(call[0]) or {}) if call else {}
                type_k = m.group(2).strip() if m else (known.get(call[1] + k) or known.get("*")) if call else None
                if not type_k:
                    texts.append("?")
                    filled["open"] += 1
                    open_.append({"at": i, "clause": place["clause"], "near": tok["text"], "collapsed": True})
                    continue
                first = k == 0 and place.get("column")         # `ts >= toDateTime64(?, 3)`: the first is the bound of ts
                stem = place["column"] if first else (call[0] if call else "value")
                name = m.group(1) if m and m.group(1) in params else _ident(m.group(1) if m else f"p_{stem}", used)
                params.setdefault(name, {"type": type_k, "column": place.get("column") if first else None, "op": f"{call[0]}()" if call else None,
                                         "source": "code", "clause": place["clause"], "filter": place.get("filter", False),
                                         **({"function": call[0]} if call else {}),
                                         **({x: place[x] for x in ("bound", "column_type") if place.get(x)} if first else {})})
                texts.append("{" + f"{name}:{type_k}" + "}")
                filled["code"] += 1
            out_tokens.append(", ".join(texts))
            continue
        if code_tok is not None and code_tok["kind"] in ("str", "num"):
            text = code_tok["text"]
            if t["kind"] == "qlist" and place.get("list"):       # ('a', 'b') in code, (?..) in the log: keep the code's list
                ct, mp = next((ct, mp) for ct, mp in zip(code_tokens, maps) if i in mp)
                j, items = mp[i], [code_tok["text"]]
                while j + 2 < len(ct) and ct[j + 1]["text"] == "," and ct[j + 2]["kind"] in ("str", "num"):
                    items.append(ct[j + 2]["text"])
                    j += 2
                text = ", ".join(items)
            out_tokens.append(text)
            filled["code"] += 1
            continue
        name_hint = None
        type_ = place.get("type")
        source = "catalog"
        if code_tok is not None and code_tok["kind"] == "param":
            m = re.match(r"\{(\w+)\s*:\s*([^{}]*)\}", code_tok["text"])
            if m:
                name_hint, type_, source = m.group(1), m.group(2).strip(), "code"
            else:
                name_hint = (code_tok["text"].lstrip(":$%(").rstrip(")s") or None) if not code_tok["text"].startswith("$") else None
                source = "code" if type_ else "catalog"
        if place.get("op") == "setting":
            out_tokens.append("''" if place.get("setting") == "log_comment" else "0")
            filled["neutral"] += 1
            continue
        if type_ and (place.get("filter") or place.get("op") in ("limit", "interval") or place.get("column") or source == "code"):
            if name_hint and name_hint in params and params[name_hint]["type"] == type_:
                name = name_hint            # the code binds one parameter in several places: one value
            else:
                stem = place.get("column") or place.get("alias") or place.get("function") or place.get("op") or "value"
                name = _ident(name_hint or f"p_{stem}", used)
            array = type_.startswith("Array(")
            bind = type_[6:-1] if place.get("list") and array and source != "code" else type_
            wrap = (t["kind"] == "qlist" or (t.get("list") and not (source == "code" and array))) and obs[i - 1]["text"] not in ("(", "[")
            shown = pg_bind_type(bind, place, pg_columns) if pg else bind
            out_tokens.append(("(" if wrap else "") + "{" + f"{name}:{shown}" + "}" + (")" if wrap else ""))
            params.setdefault(name, {"type": bind, "column": real_name.get(place.get("column") or "", place.get("column")), "op": place.get("op"), "source": source,
                                     "clause": place["clause"], "filter": place.get("filter", False),
                                     **({"pg_type": shown} if pg else {}),
                                     **{k: place[k] for k in ("bound", "column_type", "function", "wrapper", "alias", "alias_type", "value_type")
                                        if place.get(k)}})
            filled["code" if source == "code" else "catalog"] += 1
            continue
        if type_ and neutral_values and not place.get("filter"):
            out_tokens.append(neutral(type_, engine))
            filled["neutral"] += 1
            continue
        if neutral_values and not place.get("filter") and place.get("clause") in ("select", "group", "order"):
            out_tokens.append(neutral("String"))
            filled["neutral"] += 1
            continue
        filled["open"] += 1
        open_.append({"at": i, "clause": place["clause"], "near": " ".join(x["text"] for x in obs[max(i - 4, 0):i + 2])[:120]})
        out_tokens.append("?")
    fragments = []
    for ct, mp in zip(code_tokens, maps):
        back = {b: a for a, b in mp.items()}
        for j, tok in enumerate(ct):
            if tok["kind"] != "frag":
                continue
            before = max((back[k] for k in range(j) if k in back), default=-1)
            after = min((back[k] for k in range(j + 1, len(ct)) if k in back), default=len(obs))
            fragments.append({"marker": tok["text"][:80], "tokens": max(after - before - 1, 0),
                              "text": _join([x["text"] for x in obs[before + 1:after]])[:4000]})
    notes = []
    if drop_settings:
        at = max((k for k, x in enumerate(out_tokens) if x.upper() == "SETTINGS"), default=None)
        if at is not None:
            out_tokens = out_tokens[:at]
            notes.append("the statement's trailing SETTINGS were left out: the server masked their names in the log")
    if interval_guess:
        notes.append(f"{interval_guess} interval(s) the log does not keep (PostgreSQL takes no parameter there) run as the run's window, {window_hours:g} hours")
    if zones:
        notes.append(f"{zones} time zone argument(s) the log does not keep run as 'UTC'")
    for p in params.values():
        if p.get("column") in epochs:
            p["epoch_unit"] = epochs[p["column"]]           # a number column the statement reads as a time (epoch_units)
    if epochs:
        notes.append("number columns read as a time: " + ", ".join(f"{c} ({u} since the epoch)" for c, u in sorted(epochs.items())))
    sql = re.sub(r"\s+FORMAT\s+\w+\s*;?\s*$", "", _join(out_tokens), flags=re.I)     # the benchmark chooses its own output format
    return {"sql": sql, "params": params, "filled": filled, "open": open_, "fragments": fragments, "notes": notes, "epoch_columns": epochs}


def _code_values(code_tokens: list[list[dict]], maps: list[dict[int, int]], i: int) -> list[dict]:
    """The code's run of values (`'x', 3`, `?, 3`) at the place observed token i aligns with, or [] when it aligns nowhere."""
    for ct, mp in zip(code_tokens, maps):
        if i not in mp:
            continue
        j = mp[i]
        if ct[j]["kind"] not in VALUE_KINDS:
            return []
        while j >= 2 and ct[j - 1]["text"] == "," and ct[j - 2]["kind"] in VALUE_KINDS:     # the run starts at its first value
            j -= 2
        items = [ct[j]]
        while j + 2 < len(ct) and ct[j + 1]["text"] == "," and ct[j + 2]["kind"] in VALUE_KINDS:
            items.append(ct[j + 2])
            j += 2
        return items
    return []


def _join(parts: list[str]) -> str:
    """Tokens back into text: a space between two words, none around punctuation that does not need one."""
    out = ""
    for p in parts:
        if not out:
            out = p
        elif p in (",", ")", "]", ".", "::") or out.endswith(("(", "[", ".", "::")) or (p in ("(", "[") and re.search(r"\w$", out)):
            out += p
        else:
            out += " " + p
    return out


def gate(baseline: str, observed_text: str, tables: list[str]) -> dict:
    """The mechanical check: the baseline, normalized by the matcher, is the observed shape. {ok, reason?, detail?}."""
    if re.search(r"`\?`|\"\?\"", baseline):
        return {"ok": False, "reason": "identifier_masked", "detail": "the server masked a quoted name in the logged text and the code does not hold it"}
    unquoted = re.sub(r"'(?:[^'\\]|\\.|'')*'", "", baseline)
    if "?" in unquoted or re.search(r"(?<![\w$])\$\d+\b", unquoted):
        # a `?`, or a PostgreSQL `$n` no source filled: the benchmark would have no value to bind
        return {"ok": False, "reason": "value_type_open", "detail": "a value production sent could not be typed from the code or the catalog"}
    mine, theirs = match_mod.shape(baseline, tables), match_mod.shape(observed_text, tables)
    if mine == theirs or match_mod.loose(mine) == match_mod.loose(theirs):
        return {"ok": True}
    a, b = match_mod.loose(mine), match_mod.loose(theirs)
    if match_mod.IDENT in b and re.fullmatch(r"[a-z_][\w.]*".join(re.escape(p) for p in b.split(match_mod.IDENT)), a):
        return {"ok": True, "how": "identifier"}       # the server masked a name the code holds (the matcher's `identifier`)
    at = next((k for k in range(min(len(a), len(b))) if a[k] != b[k]), min(len(a), len(b)))
    return {"ok": False, "reason": "shape_differs", "detail": f"the runnable text normalizes to another shape from character {at}"}


# ---- values -----------------------------------------------------------------------------------------------------------

RANGE_OPS = ("<", ">", "<=", ">=")


def _stem(column: str) -> str:
    """Columns that hold the same thing under two names (`tenant` and `tenant_id`) take one value."""
    return re.sub(r"_(id|uuid|key)$", "", (column or "").lower())


EPOCH_SCALE = {"s": 1, "ms": 1000, "us": 1_000_000, "ns": 1_000_000_000}


def time_spec(p: dict, columns: dict[str, str]) -> dict | None:
    """Where a parameter's value falls in the run's time window, and in which form: {at, form, fmt?, int?, why}, or None
    for a value that is not a time.

    `at`: start (a lower bound, or a time the code shifts before it bounds: `ts < addDays(parse(?), 1)`), end (an upper
    bound) or mid (a time compared for equality, or `toYYYYMM(ts) = ?`). `form`: s, ms, us or ns since the epoch, text
    the server parses, or a strftime pattern (`fmt`; `int` when the value is a number such as 202611)."""
    spec = _time_spec(p, columns)
    t = p.get("type") or ""
    if spec and t.startswith("Array("):
        # the code binds a list of times (`toDate(ts) IN {days:Array(Date)}`): one, in the element's form
        inner = base_type(t[6:-1])
        if inner.startswith("Date") and not inner.startswith("DateTime"):
            spec.update(form="fmt", fmt="%Y-%m-%d", int=False)
        spec["list"] = True
    return spec


def _time_spec(p: dict, columns: dict[str, str]) -> dict | None:
    col, op = p.get("column"), p.get("op") or ""
    fn = p.get("function") or ""
    bound = p.get("bound") or (op if op in RANGE_OPS else None)
    col_type = p.get("column_type") or base_type(columns.get(col or "", ""))
    t = p.get("type") or ""
    epoch = p.get("epoch_unit")
    unit = "us" if "micro" in fn else "ms" if "milli" in fn else "ns" if "nano" in fn else None
    if p.get("wrapper") in TIME_WRAPPERS:
        kind, fmt = TIME_WRAPPERS[p["wrapper"]]
        return {"at": "mid", "form": "fmt", "fmt": fmt, "int": kind.startswith("UInt"), "why": f"{p['wrapper']}({col}) compared with a value"}
    if p.get("through") and col:
        return {"at": "start", "form": unit or "text", "why": f"a time the code passes to {fn}() and shifts with {p['through']}() before it bounds {col}"}
    if bound in RANGE_OPS and (col or p.get("alias")) and (TIME_TYPE.match((col_type if col else p.get("alias_type")) or "") or epoch):
        form = unit or epoch or ("s" if NUMBER_TYPE.match(t) and t != "Bool" else "text")
        return {"at": "start" if bound in (">", ">=") else "end", "form": form,
                "why": f"{'an upper' if bound in ('<', '<=') else 'a lower'} bound of {col or p.get('alias')}"
                       + (f" ({epoch} since the epoch, as the statement reads it)" if epoch and not unit else "")}
    if col and TIME_TYPE.match(col_type or ""):
        return {"at": "mid", "form": unit or "text", "why": f"a time the code compares {col} with"}
    if p.get("alias_type") and TIME_TYPE.match(p["alias_type"]):
        date = p["alias_type"].startswith("Date") and not p["alias_type"].startswith("DateTime")
        return {"at": "mid", "form": "fmt", "fmt": "%Y-%m-%d" if date else "%Y-%m-%d %H:%M:%S", "int": False,
                "why": f"a time the code compares {p.get('alias')} ({p['alias_type']}) with"}
    if re.match(r"(parsedatetime|todatetime|todate|fromunixtimestamp)", fn):
        # a time passed to a time function, with no column bound we can see: the window's start
        return {"at": "start", "form": unit or ("s" if fn == "fromunixtimestamp" else "text"), "why": f"a time passed to {fn}()"}
    return None


def fitting(text: str, type_: str) -> str:
    """A value of `type_` made from `text`: the server parses a String value compared with a UUID, an Enum, an IP or a
    FixedString column, and refuses one that is not of its form ("Cannot parse UUID", "Unknown element for enum").
    A UUID is derived from the text (the same text gives the same UUID), an Enum takes its first name."""
    import uuid as uuid_mod
    b = base_type(type_ or "")
    if b == "UUID":
        # "qopt:": the seed from before the rename (formerly qopt), kept so the generated values stay the same
        return str(uuid_mod.uuid5(uuid_mod.NAMESPACE_URL, "qopt:" + text))
    if b.startswith("Enum"):
        names = re.findall(r"'((?:[^'\\]|\\.)*)'\s*=", b)
        return names[0] if names else text
    if b == "IPv4":
        return f"10.0.{len(text) % 256}.{sum(map(ord, text)) % 254 + 1}"
    if b == "IPv6":
        return f"::ffff:10.0.{len(text) % 256}.{sum(map(ord, text)) % 254 + 1}"
    m = re.match(r"FixedString\((\d+)\)", b)
    if m:
        return text[:int(m.group(1))]
    return text


def time_value(spec: dict, end: datetime, window_hours: float):
    """The value of a time parameter for a window of `window_hours` that ends at `end` (time_spec)."""
    at = {"start": end - timedelta(hours=window_hours), "end": end, "mid": end - timedelta(hours=window_hours / 2)}[spec.get("at", "mid")]
    form = spec.get("form")
    if form in EPOCH_SCALE:
        value = int(at.replace(tzinfo=at.tzinfo or timezone.utc).timestamp() * EPOCH_SCALE[form])
    elif form == "fmt":
        text = at.strftime(spec.get("fmt") or "%Y-%m-%d %H:%M:%S")
        value = int(text) if spec.get("int") else text
    else:
        value = at.strftime("%Y-%m-%d %H:%M:%S")
    return [value] if spec.get("list") else value


def choose_values(params: dict[str, dict], columns: dict[str, str], finding: str, *, now: datetime, window_hours: float) -> tuple[dict, list[str]]:
    """A value for every named parameter, and the assumptions they stand on.

    Equality on a column: one value per column stem, which the candidate's own fixture puts on rows (catalog_profile.py),
    so the fit can move how many rows carry it. A time range: the last `window_hours`, in the unit the code passes
    (microseconds, milliseconds, seconds, or text the server parses). A flag the code binds: true. A count: 1000."""
    values, notes = {}, []
    by_stem: dict[str, str] = {}
    tag = finding.lower().replace("-", "")
    for name, p in params.items():
        col, op = p.get("column"), p.get("op") or ""
        t = p["type"]
        fn = p.get("function") or ""
        spec = time_spec(p, columns)
        if spec:
            # a time: kept as where it falls in the window (start, middle, end) and in which form, so the benchmark puts
            # the window where its data is (time_value, bench.anchor_times); the value here is the one for `now`
            p["time"] = spec
            values[name] = time_value(spec, now, window_hours)
            notes.append(f"{name}: {spec['why']}; the run covers the last {window_hours:g} h before the benchmark's clock")
        elif op == "flag" or t == "Bool":
            values[name] = True
            notes.append(f"{name}: a condition the code binds as a value; run as true (the log does not say which)")
        elif op == "flag_compare":
            values[name] = ""
            notes.append(f"{name}: one side of a comparison of two values the code binds; both sides run as '' (equal)")
        elif op == "limit":
            values[name] = 1000
            notes.append(f"{name}: a row limit the code binds; run with 1000 (the log does not say which)")
        elif op == "interval":
            values[name] = 1
        elif t.startswith("Array("):
            inner = base_type(t[6:-1])
            one = by_stem.setdefault(_stem(col or name), fitting(f"{_stem(col or name)}-{tag}", base_type(columns.get(col or "", "")))) \
                if inner.startswith("String") else 7
            values[name] = [one]
            notes.append(f"{name}: a list the code binds; run with one value")
        elif col and t == "String":
            stem = _stem(col)
            target = p.get("value_type") or base_type(columns.get(col, ""))
            values[name] = by_stem.setdefault(stem if target == base_type(columns.get(col, "")) else f"{stem}:{target}",
                                              fitting(f"{stem}-{tag}", target))
            if values[name] != f"{stem}-{tag}":
                notes.append(f"{name}: compared with a value of type {target}; run with {values[name]!r}, a value of that type")
        elif col and NUMBER_TYPE.match(t):
            values[name] = by_stem.setdefault(_stem(col), 7)
        else:
            vt = p.get("value_type") or ""
            if vt == "UUID":                     # `$1::uuid` with no column: a value of the type the statement casts to
                values[name] = fitting(f"{name}-{tag}", "UUID")
            elif TIME_TYPE.match(vt):
                values[name] = time_value({"at": "mid", "form": "text"}, now, window_hours)
            else:
                values[name] = "" if t == "String" else 1
            notes.append(f"{name}: no column to take a value from; run with {values[name]!r}")
    return values, notes


# ---- building the candidates --------------------------------------------------------------------------------------

def _columns_of(facts, engine: str, tables: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for name in tables:
        t = facts.tables(engine).get(name)
        for c in (t or {}).get("columns") or []:
            out.setdefault(c["name"], c.get("type", ""))
    return out


def _databases(catalog: dict) -> set[str]:
    out = set()
    for conn in (catalog.get("connections") or {}).values():
        out |= {d.get("database") for d in conn.get("databases") or [] if d.get("database")}
        out |= {t.get("database") for t in conn.get("tables") or [] if t.get("database")}
        out |= {d for d in conn.get("databases_described") or [] if d}
    return out


def _scope(inventory: dict, rank: dict | None, matchdata: dict, settings: dict, sql_cut: int) -> set[str]:
    """The call sites an observed statement is built for. `unresolved` (the default): the ones the agent rejected as
    unresolved SQL, and, of the ones it was never shown, those whose SQL it could not have read (run-time parts, or longer
    than the prompt shows). `all`: every matched call site that is not already a candidate."""
    sites = {c["id"]: c for c in inventory.get("call_sites") or [] if c.get("id")}
    candidates = {c["id"] for c in (rank or {}).get("candidates") or []}
    rejected = {r["id"]: r for r in (rank or {}).get("rejected") or [] if r.get("id")}
    out = set()
    for sid in (matchdata.get("sites") or {}):
        if sid in candidates or sid not in sites:
            continue
        s = sites[sid]
        if settings["observed_for"] == "all" and sid not in rejected:
            out.add(sid)
        elif (rejected.get(sid) or {}).get("code") == "unresolved_sql":
            out.add(sid)
        elif sid not in rejected and (has_fragment(s.get("sql") or "") or len((s.get("sql") or "").strip()) > sql_cut
                                      or not (s.get("sql") or "").strip()):
            out.add(sid)            # run-time parts, longer than the prompt shows, or no text at all (placed by a tag)
    return out


def _site_brief(s: dict) -> dict:
    return {"site_id": s["id"], "file": s.get("file", ""), "line": s.get("line", 0), "symbol": s.get("symbol", ""), "sql_hash": s.get("sql_hash", "")}


def build(inventory: dict, facts, *, rank: dict | None = None, settings: dict | None = None, previous: dict | None = None,
          engine: str | None = None, now: datetime | None = None, sql_cut: int | None = None) -> dict:
    """observed.json: candidates whose baseline is a statement production ran, the gate's rejections, the shapes below the
    line, and production statements with no place in code. `facts`: realdb.facts (the pulled files). `previous`: an
    earlier observed.json, so a shape keeps its label (O-001...) across runs."""
    from .realdb.ratios import classify
    from .rank import sql_cut_of
    settings = settings_of(settings) if settings is None or "shape_min_share" not in settings else settings
    engine = engine or (rank or {}).get("engine") or next(iter((facts.matchdata.get("engines") or {})), "")
    m = facts.match(engine) or {}
    now = now or datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    cut = sql_cut if sql_cut is not None else sql_cut_of(rank)
    workload = next((w for w in (facts.workload.get("connections") or {}).values() if w.get("engine") == engine), None)
    if workload is None and facts.out_dir is not None:
        from .dbcli import load_workload
        try:
            whole = load_workload(facts.out_dir)
        except (OSError, ValueError):
            whole = {}
        workload = next((w for w in (whole.get("connections") or {}).values() if w.get("engine") == engine), {}) or {}
    texts = {q["hash"]: q for q in (workload or {}).get("queries") or []}
    rows = {q["hash"]: q for q in m.get("queries") or []}
    sites = {c["id"]: c for c in inventory.get("call_sites") or [] if c.get("id")}
    databases = _databases(facts.catalog)
    labels: dict[str, str] = dict((previous or {}).get("labels") or {})
    next_label = max((int(v[2:]) for v in labels.values() if re.fullmatch(r"O-\d+", v)), default=0)
    scope = _scope(inventory, rank, m, settings, cut)
    total_bytes = int((m.get("workload") or {}).get("read_bytes") or 0)
    candidates, rejected, below = [], [], []
    by_hash: dict[str, dict] = {}
    gates: dict[str, dict] = {}

    def label_for(key: str) -> str:
        nonlocal next_label
        if key not in labels:
            next_label += 1
            labels[key] = f"O-{next_label:03d}"
        return labels[key]

    for sid in sorted(scope, key=lambda s: (-int((m["sites"][s] or {}).get("read_bytes") or 0), s)):
        row, site = m["sites"][sid], sites[sid]
        grade = row["match"]
        if grade not in ("exact", "template", "tag", "part"):
            continue
        hashes = [h for h in row.get("hashes") or [] if h in rows]
        site_bytes = sum(int(rows[h]["read_bytes"]) for h in hashes) or 1
        ordered = sorted(hashes, key=lambda h: -int(rows[h]["read_bytes"]))
        kept = [h for h in ordered if int(rows[h]["read_bytes"]) / site_bytes >= settings["shape_min_share"]][:int(settings["max_shapes_per_site"])]
        if not kept and ordered:
            kept = ordered[:1]          # the heaviest shape always: a site whose bytes are spread thin still has its main statement
        left = [h for h in ordered if h not in kept]
        if left:
            below.append({"site_id": sid, "shapes": len(left), "read_bytes": sum(int(rows[h]["read_bytes"]) for h in left),
                          "share_of_site_bytes": round(sum(int(rows[h]["read_bytes"]) for h in left) / site_bytes, 4)})
        for h in kept:
            q, text_row = rows[h], texts.get(h) or {}
            reason = None
            places = [sites[x] for x in q.get("site_ids") or [] if x in sites]
            if grade == "template" and len({p.get("sql_hash") for p in places}) > 1:
                reason = ("ambiguous_template", f"{len(places)} call sites with different SQL match this statement through their templates")
            text = text_row.get("text") or ""
            # `text_truncated` of older pulls compares the raw statement's length (with its literals) with the cut; the
            # normalized text is cut only when it reaches it
            limit = int((workload or {}).get("text_max_chars") or TEXT_CUT_BEFORE_SETTING)
            if reason is None and not text:
                reason = ("no_text", "the pull kept no text for this shape")
            elif reason is None and not is_read(text, text_row.get("kind")):
                reason = ("not_a_read", f"production ran it as a {(text_row.get('kind') or 'write').lower()}: candidates are reads only "
                                        "(a write changes the rows the benchmark compares results on)")
            elif reason is None and (match_mod.TEMP_TABLE.search(text) or any(match_mod.TEMP_TABLE.search(str(x)) for x in text_row.get("tables") or [])):
                reason = ("external_data", "it reads a table of external data sent with each query (_tmp_<uuid>): not in the catalog")
            elif reason is None and text_row.get("text_truncated") and len(text) >= limit:
                reason = ("text_cut_at_limit", f"the pull cut this statement's text at {limit:,} characters (db_pull.text_max_chars)")
            tables = tables_of(text, q.get("tables") or text_row.get("tables") or [], engine)
            user_tables = [t for t in tables if not (t.startswith("system") or t in ("one", "numbers"))]
            if reason is None:
                missing = [t for t in user_tables if facts.definition(engine, t) is None]
                if missing:
                    reason = ("table_not_in_catalog", f"no loadable definition for {', '.join(missing[:4])} in the pulled catalog")
                elif not user_tables:
                    reason = ("table_not_in_catalog", "no table of the pulled catalog could be read from the statement's text: "
                                                      "nothing for the benchmark to build")
            built = None
            if reason is None:
                clean = strip_databases(text, databases)
                columns = _columns_of(facts, engine, user_tables)
                code = [p["sql"] for p in places if p.get("sql")] if grade in ("part", "tag") else [site["sql"]]
                built = runnable(clean, code or [site["sql"]], columns, neutral_values=settings["neutral_values"], least=3 if grade in ("part", "tag") else 1,
                                 engine=engine, window_hours=float(settings["time_window_hours"]))
                g = gate(built["sql"], text, text_row.get("tables") or q.get("tables") or [])      # the log's names, with their database
                if not g["ok"]:
                    reason = (g["reason"], g["detail"])
            key = f"{sid}:{h}"
            if reason is not None:
                rec = {"site_id": sid, "hash": h, "located": grade, "reason": reason[0], "detail": reason[1],
                       "read_bytes": int(q["read_bytes"]), "executions": int(q["executions"]),
                       **({"open": built["open"][:6], "filled": built["filled"]} if built else {})}
                rejected.append(rec)
                gates.setdefault(sid, {"reason": reason[0], "detail": reason[1], "hash": h})
                continue
            if h in by_hash:            # the same statement from another call site: one candidate, several places
                by_hash[h]["observed"]["places"] = sorted({*by_hash[h]["observed"]["places"], sid})
                continue
            finding = label_for(key)
            values, notes = choose_values(built["params"], value_columns(columns, engine), finding, now=now,
                                          window_hours=float(settings["time_window_hours"]))
            fixed = len(match_mod.loose(match_mod.shape(site["sql"]).replace(match_mod.FRAGMENT, ""))) if grade != "part" else None
            observed_loose = len(match_mod.loose(match_mod.shape(text, text_row.get("tables") or q.get("tables") or [])))
            cand = {
                "finding": finding, "id": sid,
                "title": ("Production statement that contains " if grade == "part" else "Production statement of ") + f"{site['file'].split('/')[-1]}:{site.get('line', 0)}",
                "severity": "medium", "confidence": "high" if grade in PLACES else "medium",
                "baseline_sql": built["sql"], "params": values, "tables": user_tables, "variants": [], "causes": [],
                "assumptions": ["the statement is the one production ran (query log); values are chosen, the log has none"] + built["notes"] + notes
                               + stats_notes(m, engine),
                "origin": {"role": site.get("role") or "unknown", "kind": ((site.get("origins") or [{}])[0]).get("kind", "unknown"),
                           "entry_points": [{k: o.get(k) for k in ("kind", "name", "file", "line")} for o in (site.get("origins") or [])[:3]],
                           "path": [], "frequency": {"trigger": "unknown", "every_seconds": 0, "in_loop": bool(site.get("in_loop")),
                                                     "cache_seconds": 0, "note": ""}, "verified": False},
                "site": {**{k: site.get(k) for k in ("file", "line", "symbol", "sink", "resolution", "flags", "sql_hash")},
                         "same_sql_sites": 1, "score": 0.0, "role": site.get("role") or "unknown", "origins": site.get("origins") or [],
                         "origin_count": site.get("origin_count", 0)},
                "original_sql": site.get("sql") or "",
                "sql_from": "query_log", "located": grade,
                "observed": {
                    "hash": h, "located": grade, "how": q.get("how") or "", "window_hours": m.get("window_hours"),
                    "executions": int(q["executions"]), "read_bytes": int(q["read_bytes"]),
                    "share_of_read_bytes": round(int(q["read_bytes"]) / total_bytes, 6) if total_bytes else 0.0,
                    "share_of_site_bytes": round(int(q["read_bytes"]) / site_bytes, 4), "shapes_of_site": len(hashes),
                    "places": [sid] if grade not in ("part", "tag") else sorted({p["id"] for p in places} | {sid}),
                    "pieces": [_site_brief(p) for p in places] if grade == "part" else [],
                    # located by the application's tag: the tag, and "one of n" when it names call sites with different SQL
                    **({"tag": q.get("how") or "", "one_of": len({p.get("sql_hash") for p in places})} if grade == "tag" else {}),
                    "joining_function": _joiner(places) if grade == "part" else None,
                    "fixed_share": round(min(fixed / observed_loose, 1.0), 4) if fixed is not None and observed_loose else None,
                    "fragments": [{k: f[k] for k in ("marker", "tokens")} for f in built["fragments"]],
                    "fragments_text": built["fragments"],
                    "filled": built["filled"],
                    "params": {k: {x: v[x] for x in ("type", "column", "op", "source", "clause", "time", "epoch_unit", "alias", "bound")
                                   if v.get(x) is not None} for k, v in built["params"].items()},
                    # the run's time window (time_window_hours): bench.anchor_times ends it at the benchmark's clock
                    "time_window_hours": float(settings["time_window_hours"]),
                    **({"epoch_columns": built["epoch_columns"]} if built.get("epoch_columns") else {}),
                    "text_chars": len(text),
                    # what one run of this shape reads and returns in production: the fit's target (fidelity.py)
                    "production": {**{k: q[k] for k in ("rows_read_per_run", "bytes_read_per_run", "rows_returned_per_run", "read_bytes",
                                                        "executions", "aggregate", *match_mod.SPREAD_KEYS, *match_mod.RESOURCE_KEYS) if q.get(k) is not None},
                                   **({"max_bytes_read_per_run": int(text_row["max_read_bytes"])} if text_row.get("max_read_bytes") else {}),
                                   **production_resources(q)},
                    "normalized_text": clean[:int(settings.get("text_keep_chars", 200_000))],
                    **{k: q[k] for k in ("rows_read_per_run", "bytes_read_per_run", "rows_returned_per_run", "rows_read_per_row_returned",
                                         "bytes_read_per_row_read", "avg_ms", "p95_ms") if q.get(k) is not None},
                    **classify(text),
                    **stats_basis(m, engine),
                },
            }
            candidates.append(cand)
            by_hash[h] = cand
    user_names = {n.rsplit(".", 1)[-1].lower() for n in facts.tables(engine)}
    unlocated_built = {"considered": 0, "candidates": 0, "below_share": 0, "over_max": 0, "reasons": {}}
    if settings.get("unlocated_candidates", "postgres") in (engine, "all"):
        unlocated_built = _unlocated_candidates(m, rows, texts, sites, facts, engine, settings, databases, total_bytes, user_names,
                                                workload, now, label_for, by_hash, candidates)
    asked = {c["finding"]: c for c in (previous or {}).get("candidates") or [] if c.get("variants_asked")}
    for c in candidates:
        if c["located"] == "part":
            c["observed"]["places"] = sorted(set(c["observed"]["places"]))
        old = asked.get(c["finding"])
        if old and old.get("baseline_sql") == c["baseline_sql"]:       # the paid answer stays while the statement is the same
            c["variants"], c["variants_asked"] = old.get("variants") or [], True
    return {"schema_version": SCHEMA_VERSION, "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "engine": engine,
            "window_hours": m.get("window_hours"), "settings": {k: settings[k] for k in DEFAULTS}, "labels": labels,
            **({"agent": previous["agent"]} if (previous or {}).get("agent") else {}),
            "candidates": candidates, "rejected": rejected, "gates": gates, "below_line": below,
            "unlocated": unlocated(inventory, m, texts, databases, settings, user_names),
            "unlocated_candidates": unlocated_built,
            "scope": {"sites": len(scope), "with_candidate": len({c["id"] for c in candidates}),
                      "rejected_by_gate": len(gates.keys() - {c["id"] for c in candidates})}}


def value_columns(columns: dict[str, str], engine: str) -> dict[str, str]:
    """The column types choose_values reads: PostgreSQL's in the vocabulary of the typing rules (pg_internal)."""
    if engine != "postgres":
        return columns
    # a quoted "userId" is compared (and named in params) as userid
    return {**{k.lower(): pg_internal(v) for k, v in columns.items()}, **{k: pg_internal(v) for k, v in columns.items()}}


def stats_basis(m: dict, engine: str) -> dict:
    """What the server's statistics can and can not say about one statement, for the candidate's record."""
    if engine != "postgres":
        return {}
    return {"stats_basis": {"source": "pg_stat_statements", "since": m.get("since"), "cumulative_since_reset": True,
                            "typical_run": "mean", "per_run_distribution": False, "p99": None}}


def stats_notes(m: dict, engine: str) -> list[str]:
    if engine != "postgres":
        return []
    since = m.get("since")
    return [f"pg_stat_statements totals are cumulative since its last reset{f' ({since})' if since else ''}, not a window: "
            "runs and bytes are counted from then",
            "pg_stat_statements keeps no per-run distribution: the typical run is the mean run (total / calls), and there is "
            "no 99th-percentile run, so no heavy run is judged"]


def _unlocated_candidates(m: dict, rows: dict, texts: dict, sites: dict, facts, engine: str, settings: dict, databases: set[str],
                          total_bytes: int, user_names: set[str], workload: dict | None, now: datetime, label_for, by_hash: dict,
                          candidates: list[dict]) -> dict:
    """Production statements with no place in code (or only a likely one) as benchmark candidates, heaviest first: reads
    only, not the server's catalog (tooling), from `unlocated_candidate_min_share` of all bytes read, at most
    `unlocated_candidates_max`. Each passes the same steps as a located one (fill from the catalog, gate, values); it
    carries no file and line, and a likely match's places only as possible places. Appends to `candidates` and returns
    the counts: {considered, candidates, below_share, over_max, reasons, rejected[]}."""
    from collections import Counter
    floor, most = float(settings["unlocated_candidate_min_share"]), int(settings["unlocated_candidates_max"])
    reasons: Counter = Counter()
    out = {"considered": 0, "candidates": 0, "below_share": 0, "over_max": 0, "min_share": floor, "max": most, "rejected": []}
    limit = int((workload or {}).get("text_max_chars") or TEXT_CUT_BEFORE_SETTING)
    free = sorted((q for q in m.get("queries") or [] if q.get("match") in ("none", "likely")), key=lambda q: -int(q.get("read_bytes") or 0))
    for q in free:
        h = str(q.get("hash"))
        if h in by_hash:
            continue
        out["considered"] += 1
        text_row = texts.get(h) or {}
        text = text_row.get("text") or ""
        tables = tables_of(text, q.get("tables") or text_row.get("tables") or [], engine)
        if text and not is_read(text, text_row.get("kind")):
            reasons["not_a_read"] += 1
            continue
        if tooling(tables, text, user_names):
            reasons["tooling"] += 1
            continue
        share = int(q.get("read_bytes") or 0) / total_bytes if total_bytes else 0.0
        if share < floor:
            out["below_share"] += 1
            continue
        if out["candidates"] >= most:
            out["over_max"] += 1
            continue
        reason = None
        user_tables = [t for t in tables if not catalog_table(t, text)]
        if not text:
            reason = ("no_text", "the pull kept no text for this shape")
        elif match_mod.TEMP_TABLE.search(text):
            reason = ("external_data", "it reads a table of external data sent with each query (_tmp_<uuid>): not in the catalog")
        elif text_row.get("text_truncated") and len(text) >= limit:
            reason = ("text_cut_at_limit", f"the pull cut this statement's text at {limit:,} characters (db_pull.text_max_chars)")
        elif not user_tables or any(facts.definition(engine, t) is None for t in user_tables):
            missing = [t for t in user_tables if facts.definition(engine, t) is None]
            reason = ("table_not_in_catalog", f"no loadable definition for {', '.join(missing[:4])} in the pulled catalog" if missing
                      else "no table of the pulled catalog could be read from the statement's text")
        built = None
        if reason is None:
            clean = strip_databases(text, databases)
            columns = _columns_of(facts, engine, user_tables)
            built = runnable(clean, [""], columns, neutral_values=settings["neutral_values"], least=3, engine=engine,
                             window_hours=float(settings["time_window_hours"]))
            g = gate(built["sql"], text, text_row.get("tables") or q.get("tables") or [])
            if not g["ok"]:
                reason = (g["reason"], g["detail"])
        if reason is not None:
            reasons[reason[0]] += 1
            out["rejected"].append({"hash": h, "match": q.get("match"), "reason": reason[0], "detail": reason[1],
                                    "read_bytes": int(q.get("read_bytes") or 0), "executions": int(q.get("executions") or 0),
                                    "share_of_read_bytes": round(share, 6), **({"open": built["open"][:6]} if built else {})})
            continue
        finding = label_for(f"shape:{h}")
        values, notes = choose_values(built["params"], value_columns(columns, engine), finding, now=now,
                                      window_hours=float(settings["time_window_hours"]))
        possible = [{"site_id": sid, "file": sites[sid].get("file", ""), "symbol": sites[sid].get("symbol", ""),
                     "basis": "same tables and nearly the same tokens (a likely match): not proof"}
                    for sid in q.get("site_ids") or [] if sid in sites][:5] if q.get("match") == "likely" else []
        cand = {
            "finding": finding, "id": f"shape-{h}", "title": "Production statement with no place in code",
            "severity": "medium", "confidence": "medium",
            "baseline_sql": built["sql"], "params": values, "tables": user_tables, "variants": [], "causes": [],
            "assumptions": ["the statement is the one production ran (query log); values are chosen, the log has none",
                            "no call site in the scanned code matches it" + (" for sure; a likely match is listed as a possible place" if possible else "")]
                           + built["notes"] + notes + stats_notes(m, engine),
            "origin": {"role": "unknown", "kind": "unknown", "entry_points": [], "path": [],
                       "frequency": {"trigger": "unknown", "every_seconds": 0, "in_loop": False, "cache_seconds": 0, "note": ""}, "verified": False},
            "site": {"file": "", "line": 0, "symbol": "", "sink": "", "resolution": "", "flags": [], "sql_hash": "", "same_sql_sites": 0,
                     "score": 0.0, "role": "unknown", "origins": [], "origin_count": 0},
            "original_sql": "", "sql_from": "query_log", "located": q.get("match") or "none",
            "observed": {
                "hash": h, "located": q.get("match") or "none", "how": q.get("how") or "", "window_hours": m.get("window_hours"),
                "executions": int(q.get("executions") or 0), "read_bytes": int(q.get("read_bytes") or 0),
                "share_of_read_bytes": round(share, 6), "share_of_site_bytes": 1.0, "shapes_of_site": 1, "places": [],
                "possible_places": possible, "pieces": [], "joining_function": None, "fixed_share": None,
                "fragments": [], "fragments_text": [], "filled": built["filled"],
                "params": {k: {x: v[x] for x in ("type", "column", "op", "source", "clause", "time", "epoch_unit", "alias", "bound")
                               if v.get(x) is not None} for k, v in built["params"].items()},
                "time_window_hours": float(settings["time_window_hours"]),
                **({"epoch_columns": built["epoch_columns"]} if built.get("epoch_columns") else {}),
                "text_chars": len(text),
                "production": {**{k: q[k] for k in ("rows_read_per_run", "bytes_read_per_run", "rows_returned_per_run", "read_bytes",
                                                    "executions", "aggregate", *match_mod.SPREAD_KEYS, *match_mod.RESOURCE_KEYS) if q.get(k) is not None},
                               **({"max_bytes_read_per_run": int(text_row["max_read_bytes"])} if text_row.get("max_read_bytes") else {}),
                               **production_resources(q)},
                "normalized_text": clean[:int(settings.get("text_keep_chars", 200_000))],
                **{k: q[k] for k in ("rows_read_per_run", "bytes_read_per_run", "rows_returned_per_run", "rows_read_per_row_returned",
                                     "bytes_read_per_row_read", "avg_ms", "p95_ms") if q.get(k) is not None},
                **stats_basis(m, engine),
            },
        }
        from .realdb.ratios import classify
        cand["observed"].update(classify(text))
        candidates.append(cand)
        by_hash[h] = cand
        out["candidates"] += 1
    out["reasons"] = dict(reasons.most_common())
    return out


# ---- the paid step: an agent proposes variants of the statement as production ran it ----------------------------------

VARIANT_BATCH = 20                 # statements per agent call
VARIANTS_PROMPT_REV = "observed-1"  # bumped when the instructions change answers: stored answers are asked again


def variants_estimate(observed_doc: dict, only: list[str] | None = None) -> dict:
    """What `codecop rank --observed-variants` would cost, at the rank stage's measured cost per query (an estimate)."""
    from .rank import COST_PER_QUERY_USD
    todo = [c for c in observed_doc.get("candidates") or [] if not c.get("variants_asked") and (not only or c["finding"] in only)]
    n = len(todo)
    return {"statements": n, "batches": -(-n // VARIANT_BATCH) if n else 0,
            "cost_low_usd": round(n * COST_PER_QUERY_USD[0], 2), "cost_high_usd": round(n * COST_PER_QUERY_USD[1], 2),
            "findings": [c["finding"] for c in todo]}


def variants_schema() -> dict:
    from .rank import load_schema
    variant = load_schema("rank_output")["properties"]["candidates"]["items"]["properties"]["variants"]
    return {"type": "object", "required": ["candidates"], "additionalProperties": False, "properties": {"candidates": {"type": "array", "items": {
        "type": "object", "required": ["id", "variants"], "additionalProperties": False,
        "properties": {"id": {"type": "string"}, "variants": variant}}}}}


def variants_prompt(cands: list[dict], definitions: list[dict], engine: str, version: str) -> str:
    from . import engines
    from .rank import _fill, load_prompt
    statements = "\n\n".join(
        f"### {c['finding']}\ncall site: {c['site']['file']}:{c['site']['line']}"
        + (" (one of the places that build it)" if c.get("located") == "part" else "")
        + f"\nruns in the window: {c['observed']['executions']:,}; tables: {', '.join(c['tables'])}\n```sql\n{c['baseline_sql']}\n```" for c in cands)
    tables = "\n\n".join(f"### {d['name']}\n```sql\n{d['create_sql'].strip()}\n```" for d in definitions) or "(none)"
    return _fill(load_prompt("observed_variants"), {"engine": engines.get(engine).label, "engine_version": version,
                                                    "tables": tables, "statements": statements})


def variants_answer_key(c: dict, answers, engine: str) -> str:
    """The answer store's key of one statement's variants question (verdicts.Answers)."""
    from . import engines, verdicts
    full = variants_schema()
    full["properties"]["candidates"]["items"]["properties"]["variants"]["items"]["properties"]["kind"]["enum"] = list(engines.get(engine).variant_kinds)
    pv = verdicts.prompt_version(VARIANTS_PROMPT_REV, json.dumps(full, sort_keys=True))
    return answers.key("observed", c.get("baseline_sql") or "", c.get("tables") or [], pv)


def ask_for_variants(observed_doc: dict, definitions: list[dict], root, runner, *, engine: str, version: str, model: str | None = None,
                     max_budget_usd: float | None = None, only: list[str] | None = None, batch_size: int | None = None,
                     answers=None, fresh=False) -> dict:
    """Run the paid step: the agent proposes variants; the baseline stays the statement production ran. Changes
    `observed_doc` in place (variants, `variants_asked`, the cost ledger) and returns {asked, with_variants, cost_usd}.
    `answers` (verdicts.Answers): a statement answered before, with the same text on the same table definitions, takes its
    stored answer and is not asked; every answer is stored there."""
    from . import engines, verdicts
    todo = [c for c in observed_doc.get("candidates") or [] if not c.get("variants_asked") and (not only or c["finding"] in only)]
    full = variants_schema()
    full["properties"]["candidates"]["items"]["properties"]["variants"]["items"]["properties"]["kind"]["enum"] = list(engines.get(engine).variant_kinds)
    pv = verdicts.prompt_version(VARIANTS_PROMPT_REV, json.dumps(full, sort_keys=True))
    reused = 0
    if answers is not None:
        # answered before for the statement as production runs it now, on the same table definitions: not asked again
        left = []
        for c in todo:
            rec = answers.get(answers.key("observed", c.get("baseline_sql") or "", c.get("tables") or [], pv), fresh,
                              ref=c["finding"], file=(c.get("site") or {}).get("file") or "")
            if rec is None:
                left.append(c)
                continue
            c["variants"] = list((rec.get("answer") or {}).get("variants") or [])
            c["variants_asked"] = True
            c["answered_before"] = True
            reused += 1
        todo = left
    spent, asked, got = 0.0, 0, 0
    ledger = observed_doc.setdefault("agent", {"calls": []})
    size = max(int(batch_size or VARIANT_BATCH), 1)     # `[agent] items_per_call.observed`
    stopped = limited = False
    for i in range(0, len(todo), size):
        batch = todo[i:i + size]
        names = {t for c in batch for t in c["tables"]}
        prompt = variants_prompt(batch, [d for d in definitions if d["name"] in names], engine, version)
        left = None if max_budget_usd is None else max(max_budget_usd - spent, 0.0)
        if left is not None and left <= 0:
            stopped = True
            break
        if hasattr(runner, "tell"):
            runner.tell("observed", len(batch))
        try:
            result = runner.run(prompt, full, root, model=model, max_budget_usd=left)
        except UsageLimitError:
            stopped = limited = True    # the agent's usage limit: what was asked so far is kept, the rest is said
            break
        except AgentError as e:
            if "budget" not in str(e).lower():
                raise
            stopped = True              # the run budget is reached: what was asked so far is kept
            break
        spent += float(result.cost_usd or 0)
        ledger["calls"].append({"findings": [c["finding"] for c in batch], "cost_usd": round(float(result.cost_usd or 0), 6),
                                "model": result.model, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
        by_id = {c["finding"]: c for c in batch}
        for entry in (result.output or {}).get("candidates") or []:
            c = by_id.get(entry.get("id"))
            if c is None:
                continue                # an id that was not asked about is the agent's mistake: dropped
            c["variants"] = [v for v in entry.get("variants") or [] if v.get("sql")][:3]
            got += bool(c["variants"])
        for c in batch:
            c["variants_asked"] = True
            asked += 1
            if answers is not None:
                answers.put(answers.key("observed", c.get("baseline_sql") or "", c.get("tables") or [], pv),
                            {"kind": "observed", "id": c["finding"], "answer": {"variants": list(c.get("variants") or [])},
                             "model": result.model}, save=False)
        if answers is not None:
            answers.save()
    ledger["cost_total_usd"] = round(sum(x["cost_usd"] for x in ledger["calls"]), 4)
    return {"asked": asked, "with_variants": got, "cost_usd": round(spent, 4), "stopped_by_budget": stopped and not limited,
            "stopped_by_limit": limited, "not_asked": len(todo) - asked, "answered_before": reused}


WHO = ("your_tables", "system", "mixed", "other_service")


def unlocated(inventory: dict, m: dict, texts: dict[str, dict], databases: set[str], settings: dict,
              user_names: set[str] | None = None) -> dict:
    """Production statements with no located call site: {shapes, read_bytes, executions, share_of_read_bytes, by_who, statements}.

    Each statement: its hash, load, tables (without database), who it most likely comes from by the tables it reads
    (`your_tables`: every table it reads is read or defined by the scanned code; `system`: the server's own catalog only
    (ClickHouse system.*, PostgreSQL pg_* and information_schema.*: tooling, not the application's load, `tooling`); `mixed`;
    `other_service`: no scanned code names any of them), and, for a `likely` match, the possible places with the token
    agreement. A possible place is never a location: no file and line is given as where the statement comes from."""
    sites = {c["id"]: c for c in inventory.get("call_sites") or [] if c.get("id")}
    known = {t.rsplit(".", 1)[-1].lower() for c in inventory.get("call_sites") or [] for t in c.get("tables") or []}
    known |= {t["name"].rsplit(".", 1)[-1].lower() for t in inventory.get("tables") or [] if t.get("name")}
    total = int((m.get("workload") or {}).get("read_bytes") or 0)
    total_exec = int((m.get("workload") or {}).get("executions") or 0)
    rows = [q for q in m.get("queries") or [] if q.get("match") in ("none", "likely")]
    rows.sort(key=lambda q: -int(q.get("read_bytes") or 0))
    out = []
    for q in rows:
        tables = [t for t in q.get("tables") or [] if not match_mod.TEMP_TABLE.search(t)]
        text = (texts.get(q["hash"]) or {}).get("text") or ""
        system = [t for t in tables if catalog_table(t, text) or (not text and t in CATALOG_NAMES)]
        user = [t for t in tables if t not in system]
        is_tooling = tooling(tables, text, user_names) if text else bool(tables) and not user
        who = ("system" if is_tooling or (tables and not user) else "your_tables" if user and all(t in known for t in user)
               else "mixed" if any(t in known for t in user) else "other_service")
        row = {"hash": q["hash"], "match": q["match"], "executions": int(q["executions"]), "read_bytes": int(q["read_bytes"]),
               "share_of_read_bytes": round(int(q["read_bytes"]) / total, 6) if total else 0.0, "tables": tables, "who": who,
               **({"tooling": True} if who == "system" else {}),
               **({"read": is_read(text, (texts.get(q["hash"]) or {}).get("kind"))} if text else {}),
               **{k: q[k] for k in ("avg_ms", "rows_read_per_run", "rows_returned_per_run", "aggregate", "aggregate_kind") if q.get(k) is not None}}
        if q["match"] == "likely":
            row["possible_places"] = [{"site_id": sid, "file": sites[sid].get("file", ""), "symbol": sites[sid].get("symbol", ""),
                                       "basis": "same tables and nearly the same tokens (a likely match): not proof"}
                                      for sid in q.get("site_ids") or [] if sid in sites][:5]
        if text:
            row["normalized_text"] = strip_databases(text, databases)[:20_000]
        out.append(row)
    listed = [r for r in out if r["share_of_read_bytes"] >= float(settings["unlocated_min_share"])][:int(settings["unlocated_max"])]
    by_who = {w: {"shapes": sum(1 for r in out if r["who"] == w), "read_bytes": sum(r["read_bytes"] for r in out if r["who"] == w),
                  "executions": sum(r["executions"] for r in out if r["who"] == w)} for w in WHO}
    for v in by_who.values():
        v["share_of_read_bytes"] = round(v["read_bytes"] / total, 4) if total else 0.0
    b, n = sum(r["read_bytes"] for r in out), sum(r["executions"] for r in out)
    return {"shapes": len(out), "read_bytes": b, "executions": n, "share_of_read_bytes": round(b / total, 4) if total else 0.0,
            "share_of_executions": round(n / total_exec, 4) if total_exec else 0.0,
            "likely": sum(1 for r in out if r["match"] == "likely"), "by_who": by_who, "listed": len(listed), "statements": listed}


def _joiner(pieces: list[dict]) -> dict | None:
    """The function that joins the pieces, when every piece is reached from one function in the inventory's call paths:
    {symbol, file, line}. None when the pieces share no caller (the finding then says the joining code was not found)."""
    common = None
    for p in pieces:
        names = {(o.get("name"), o.get("file"), o.get("line")) for o in p.get("origins") or []}
        common = names if common is None else common & names
    if common and len(pieces) > 1:
        name, file, line = sorted(common, key=lambda x: (str(x[1]), x[2] or 0))[0]
        return {"symbol": name, "file": file, "line": line}
    return None
