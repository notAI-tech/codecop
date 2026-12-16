"""SQL analysis shared by every language: statement kind, tables, engine guess,
cheap heuristic flags and the stable fingerprint. No LLM, no database."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp

from . import sqlglot_compat as compat      # ClickHouse aggregates sqlglot's list lacks; LIMIT BY followed by LIMIT


logging.getLogger("sqlglot").setLevel(logging.ERROR)

PLACEHOLDER = re.compile(r"«[^»]*»")   # a run-time part of a SQL template (same marker as discover.base)
RUNTIME_EXPR = re.compile(r"«(?!if\(|or:)[^»]*»")     # one that is an expression of the code, not a conditional SQL clause

# ClickHouse's FINAL modifies a table in FROM or JOIN (`FROM t FINAL`, `FROM t AS a FINAL`); a column named `final` is not it
CH_FINAL = r"\b(?:FROM|JOIN)\s+[\w.`\"]+(?:\s+(?:AS\s+)?(?!(?:FINAL|WHERE|ON|USING|SET|ORDER|GROUP|HAVING|LIMIT)\b)\w+)?\s+FINAL\b"
CLICKHOUSE = re.compile(
    CH_FINAL + r"|\bPREWHERE\b|\{\w+\s*:\s*[A-Z][\w() ,]*\}|\bENGINE\s*=|\btoStartOf\w+\(|\btoYYYYMM|\barrayJoin\(|"
    r"\buniq(?:Exact|Combined)?\(|\bSETTINGS\s+\w+\s*=|\bcountIf\(|\bsumIf\(|\bargMax\(|\bargMin\(|\bsystem\.\w+|"
    r"\bFORMAT\s+(?:JSON|TSV|CSV|Vertical)|\bLowCardinality\(|\btoDate(?:Time)?(?:64)?\(|\bALTER\s+TABLE\s+\S+\s+(?:UPDATE|DELETE)\b|"
    r"\bOPTIMIZE\s+TABLE\b|\bquantile\w*\(|\bJSONExtract\w*\(|\bgroupArray\(|\bARRAY\s+JOIN\b|\bLIMIT\s+\d+\s+BY\b|"
    r"\bGLOBAL\s+(?:(?:ANY|ALL|ASOF|SEMI|ANTI|INNER|LEFT|RIGHT|FULL|OUTER|CROSS)\s+)*JOIN\b|\bGLOBAL\s+(?:NOT\s+)?IN\b|"
    r"\bWITH\s+TOTALS\b|\bcurrentDatabase\(\)|\bON\s+CLUSTER\b|\bNullable\(",
    re.I,
)
# functions only ClickHouse has (a statement in a project with ClickHouse and another store, no other evidence). Weak
# alone: a name like toString( is common in code, so discover takes them as ClickHouse only in a project with ClickHouse
CLICKHOUSE_FUNCS = re.compile(
    r"\bformatDateTime\(|\btoString\(|\bto(?:U?Int(?:8|16|32|64)|Float(?:32|64)|UUID|Decimal\d+|UnixTimestamp)\(|"
    r"\bfromUnixTimestamp\w*\(|\banyLast\(|\bgroupUniqArray\(|\barray(?:Map|Filter|Exists|Sort|Distinct|StringConcat)\(|"
    r"\bsumMap\(|\bmapKeys\(|\btupleElement\(|\buniqHLL12\(|\btoIntervalDay\(|\bmultiIf\(|\bsimpleJSONExtract\w*\(",
    re.I,
)
CLICKHOUSE_SYNTAX = CLICKHOUSE
CLICKHOUSE = re.compile(CLICKHOUSE_SYNTAX.pattern + "|" + CLICKHOUSE_FUNCS.pattern, re.I)
POSTGRES = re.compile(r"\$\d+\b|::\w+|\bRETURNING\b|\bILIKE\b|\bON\s+CONFLICT\b|\bpg_\w+|\bFOR\s+UPDATE\b|\bjsonb\w*\b|\bNOW\(\)\s*-\s*INTERVAL\s+'|"
                      # schema statements only PostgreSQL writes (migrations): comments on objects, plpgsql, its own types
                      r"\bCOMMENT\s+ON\s+(?:TABLE|COLUMN|SCHEMA|INDEX|FUNCTION|VIEW|TYPE|CONSTRAINT|MATERIALIZED\s+VIEW)\b|"
                      r"\bLANGUAGE\s+plpgsql\b|\bCREATE\s+EXTENSION\b|\bINDEX\s+CONCURRENTLY\b|\bUSING\s+(?:gin|gist|brin)\b|"
                      r"\btimestamptz\b|\bbigserial\b", re.I)
# A cast to a type only ClickHouse has (`x::Nullable(String)`, `n::UInt32`): ClickHouse evidence, and not the
# Postgres evidence a `::` cast otherwise is. Case-sensitive: Postgres writes `::int8`, ClickHouse `::Int8`.
CLICKHOUSE_CAST = re.compile(r"::(?:Nullable|LowCardinality|UInt(?:8|16|32|64|128|256)|Int(?:8|16|32|64|128|256)|Float(?:32|64)|"
                             r"String|FixedString|DateTime(?:64)?|Date32|Array|Map|Tuple)\b")
# MySQL and MariaDB only: full-text MATCH ... AGAINST, upserts, index hints, storage engines.
MYSQL = re.compile(
    r"\bMATCH\s*\((?:[^()]|\([^()]*\))*\)\s*AGAINST\s*\(|\bON\s+DUPLICATE\s+KEY\s+UPDATE\b|\bSTRAIGHT_JOIN\b|\bINSERT\s+IGNORE\b|"
    r"\bLOCK\s+IN\s+SHARE\s+MODE\b|\bSQL_CALC_FOUND_ROWS\b|\b(?:FORCE|USE|IGNORE)\s+INDEX\s*\(|"
    r"\bENGINE\s*=\s*(?:InnoDB|MyISAM|Aria)\b|\bAUTO_INCREMENT\b|\bCHARACTER\s+SET\s+utf8", re.I)
MYSQL_STORAGE = re.compile(r"\bENGINE\s*=\s*(?:InnoDB|MyISAM|Aria)\b", re.I)
# Postgres-looking syntax that the named engine accepts too: not evidence against a call that is known to go
# to that engine (SQLite has RETURNING and ON CONFLICT; MySQL has FOR UPDATE; ClickHouse has `::` casts).
SHARED_WITH_POSTGRES = {
    "clickhouse": re.compile(r"::\w+", re.I),
    "sqlite": re.compile(r"\$\d+\b|\bRETURNING\b|\bON\s+CONFLICT\b", re.I),
    "mysql": re.compile(r"\bFOR\s+UPDATE\b|\bNOW\(\)\s*-\s*INTERVAL\s+'", re.I),
}
# More of the same for ClickHouse, counted only when the call's own receiver names ClickHouse
# (`chConn.Select`): clickhouse-go binds `$1`, but a file that imports the ClickHouse driver may
# still send `$1` to Postgres through another client, so the file's imports alone do not excuse it.
SHARED_WITH_POSTGRES_BY_RECEIVER = {
    "clickhouse": re.compile(r"\$\d+\b|::\w+|\bILIKE\b|\bNOW\(\)\s*-\s*INTERVAL\s+'", re.I),
}
# Syntax ClickHouse does not have: a statement written with it does not run there, whatever table it names.
NOT_CLICKHOUSE = re.compile(r"\bON\s+CONFLICT\b|\bRETURNING\b|\bFOR\s+UPDATE\b|\bPRAGMA\b|\bAUTOINCREMENT\b|"
                            r"\bINSERT\s+OR\s+(?:REPLACE|IGNORE)\b|\bON\s+DUPLICATE\s+KEY\b|\bSERIAL\b", re.I)
SQLITE = re.compile(r"\bPRAGMA\b|\bsqlite_master\b|\bAUTOINCREMENT\b|\bINSERT\s+OR\s+(?:REPLACE|IGNORE)\b|\bWITHOUT\s+ROWID\b|\bstrftime\(", re.I)

KIND_RE = re.compile(r"^\s*(?:--[^\n]*\n\s*|/\*.*?\*/\s*)*\(?\s*(\w+)(?:\s+(\w+))?", re.S)
FROM_RE = re.compile(r"\b(?:FROM|JOIN|INTO|UPDATE|TABLE(?:\s+IF\s+(?:NOT\s+)?EXISTS)?)\s+((?:[\w`\"]+|«[^»]*»)(?:\.(?:[\w`\"]+|«[^»]*»))?)", re.I)
NOT_TABLES = {"select", "set", "values", "if", "final", "where", "lateral", "unnest", "exists", "only", "numbers", "as", "function"}
CTE_RE = re.compile(r"(?:\bWITH\s+(?:RECURSIVE\s+)?|,\s*)([A-Za-z_]\w*)\s*(?:\([\w\s,]*\)\s*)?AS\s+(?:(?:NOT\s+)?MATERIALIZED\s+)?\(", re.I)
# `x IS DISTINCT FROM y` and `extract(epoch FROM col)` use FROM without naming a table
FROM_NOISE = re.compile(r"\bDISTINCT\s+FROM\b|\b(?:extract|substring|trim|overlay|position)\s*\([^()]*?\bFROM\b", re.I)


def _strip_text(sql: str) -> str:
    """Comments and string literals removed: prose in them is not SQL."""
    s = re.sub(r"--[^\n]*", " ", sql.replace("\x00", " "))     # NUL marks the held parts below (a binary file's text has some)
    s = re.sub(r"/\*.*?\*/", " ", s, flags=re.S)
    held: list[str] = []

    def hold(m: re.Match) -> str:      # a run-time part may contain quotes of its own
        held.append(m.group(0))
        return f"\x00{len(held) - 1}\x00"

    s = re.sub(r"'(?:[^'\\]|\\.|'')*'", "''", PLACEHOLDER.sub(hold, s))
    return re.sub(r"\x00(\d+)\x00", lambda m: held[int(m.group(1))], s)


def fallback_tables(sql: str) -> tuple[list[str], list[str]]:
    """(tables, CTE names) by pattern, for a statement no parser accepts."""
    text = FROM_NOISE.sub(" ", _strip_text(sql))
    ctes = [m.group(1) for m in CTE_RE.finditer(text)]
    lowered = {c.lower() for c in ctes}
    seen: list[str] = []
    for m in FROM_RE.finditer(text):
        reads = m.group(0).split(None, 1)[0].upper() in ("FROM", "JOIN")
        if reads and text[m.end():].lstrip().startswith("("):      # FROM jsonb_to_recordset(...): a function, not a table
            continue
        name = m.group(1).replace("`", "").replace('"', "")
        if name.lower() in NOT_TABLES or name.lower() in lowered or name in seen:
            continue
        seen.append(name)
    return seen, ctes


@dataclass
class SqlInfo:
    kind: str = "other"          # select | insert | update | delete | ddl | other
    tables: list[str] = field(default_factory=list)
    ctes: list[str] = field(default_factory=list)    # names this statement defines with WITH: never tables
    flags: list[str] = field(default_factory=list)
    engine: str = ""             # clickhouse | postgres | sqlite | mysql | "" (unknown); cypher, jpql are not SQL
    # How the engine was decided. Per statement: sql (dialect syntax) | hint (sink rule or the file's driver
    # imports) | receiver (the callee's receiver names the engine) | path (a directory names it) | table (the
    # tables it reads are defined for that engine). Project-wide, never a per-statement guess: default (set in
    # codecop.toml or --default-engine) | inferred (the project's drivers, migrations and config agree on one engine).
    engine_basis: str = ""
    parse_ok: bool = False
    normalized: str = ""
    sql_hash: str = ""           # fingerprint of the SQL alone: matches query logs across call sites
    # The same, from the text alone (comments out, literals and numbers replaced, whitespace collapsed): it does
    # not depend on the engine label, so correcting a label later does not change it. `sql_hash` is written in
    # the engine's dialect and does.
    text_hash: str = ""


NON_SQL = ("cypher", "jpql", "mongodb")


_COMMENT_OR_TEXT = re.compile(r"--[^\n]*|/\*.*?\*/|'(?:[^'\\]|''|\\.)*'", re.S)


def code_only(sql: str) -> str:
    """The statement with its comments removed and every string literal emptied (`'...'` -> `''`)."""
    return _COMMENT_OR_TEXT.sub(lambda m: "''" if m.group(0).startswith("'") else " ", sql or "")


def clickhouse_syntax(sql: str) -> bool:
    """The statement has syntax only ClickHouse writes (FINAL, PREWHERE, ENGINE =, a ClickHouse cast), not only one of
    its function names."""
    sql = RUNTIME_EXPR.sub("?", code_only(sql))
    return len(CLICKHOUSE_SYNTAX.findall(sql)) > len(MYSQL_STORAGE.findall(sql)) or bool(CLICKHOUSE_CAST.search(sql))


def guess_engine(sql: str, hint: str, by_receiver: bool = False) -> tuple[str, str]:
    """SQL features beat the sink or import hint, because one file often talks to two stores.

    Only features that tell the engines apart count: syntax the hinted engine shares with Postgres does not
    turn a ClickHouse, SQLite or MySQL call into a Postgres one. `by_receiver`: the hint is the receiver of
    this very call, which excuses more than a hint about the whole file."""
    if hint in NON_SQL:
        return hint, "hint"    # Cypher and JPQL are not SQL: the sink decides, never the text
    sql = code_only(sql)       # a comment or a string literal that mentions FINAL or ENGINE says nothing about the dialect
    # a run-time part is the program's code (`«options.get(i).toString()»`), not SQL: its calls say nothing about the
    # dialect. A conditional clause («if(c): AND ...», «or: ...») holds SQL and is kept.
    sql = RUNTIME_EXPR.sub("?", sql)
    ch, pg, lite = len(CLICKHOUSE.findall(sql)), len(POSTGRES.findall(sql)), len(SQLITE.findall(sql))
    my = len(MYSQL.findall(sql))
    ch -= len(MYSQL_STORAGE.findall(sql))      # ENGINE = InnoDB is not a ClickHouse table engine
    casts = len(CLICKHOUSE_CAST.findall(sql))
    ch, pg = ch + casts, pg - casts
    shared = (SHARED_WITH_POSTGRES_BY_RECEIVER.get(hint) if by_receiver else None) or SHARED_WITH_POSTGRES.get(hint)
    if shared is not None:
        pg -= len(shared.findall(sql))
    best = max(ch, pg, lite, my)
    if best > 0:
        top = [name for name, n in (("clickhouse", ch), ("postgres", pg), ("sqlite", lite), ("mysql", my)) if n == best]
        if len(top) == 1:
            return top[0], "sql"
    return (hint, "hint") if hint else ("", "")


# A table name that a template fills in at run time, in a form no extractor can evaluate: `@@table_logs@@`
# (replaced by the program), `{{.Table}}` / `{{ table }}` (Go templates, Jinja), `${table}` (shells, Kotlin, JS).
TEMPLATE_TOKEN = re.compile(r"@@(\w+)@@|\{\{-?\s*\.?([\w.]+)\s*-?\}\}|\$\{([\w.]+)\}")
# `{table}` (str.format) only where a table is named: single braces are also ClickHouse parameters and JSON.
BRACE_TABLE = re.compile(r"(\b(?:FROM|JOIN|INTO|UPDATE|TABLE(?:\s+IF\s+(?:NOT\s+)?EXISTS)?)\s+(?:[\w`\"]+\.)?)\{(\w+)\}", re.I)
_AFFIX = re.compile(r"^(?:table|tbl|tb)_|_(?:table|tbl|table_name|tablename|tbl_name)$", re.I)


def template_name_candidates(inner: str) -> list[str]:
    """Names a template token may stand for: `table_otel_logs` -> otel_logs, `.LogsTable` -> logs."""
    last = inner.split(".")[-1]
    snake = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", last).lower()
    out: list[str] = []
    for name in (inner, last, snake):
        for cand in (name, _AFFIX.sub("", name), _AFFIX.sub("", _AFFIX.sub("", name))):
            if cand and cand not in out:
                out.append(cand)
    return out


def has_template_tokens(sql: str) -> bool:
    return bool(TEMPLATE_TOKEN.search(sql) or BRACE_TABLE.search(sql))


_TABLE_POSITION = re.compile(r"\b(?:FROM|JOIN|INTO|UPDATE|TABLE(?:\s+IF\s+(?:NOT\s+)?EXISTS)?)\s+(?:[\w`\"]+\.)?$", re.I)


def resolve_template_tokens(sql: str, lookup) -> tuple[str, dict[str, str]]:
    """Rewrite template tokens. Where a table is named (after FROM, JOIN, INTO, UPDATE, TABLE) the token becomes
    the table name when `lookup(candidates)` knows it; every other token becomes a run-time part «token».
    Returns the rewritten SQL and {token: table name} for the ones that were resolved."""
    resolved: dict[str, str] = {}

    def swap(token: str, inner: str, before: str) -> str:
        name = lookup(template_name_candidates(inner)) if _TABLE_POSITION.search(before[-80:]) else None
        if name:
            resolved[token] = name
            return name
        return "«" + token.replace("»", ">") + "»"

    out = BRACE_TABLE.sub(lambda m: m.group(1) + swap("{" + m.group(2) + "}", m.group(2), m.group(1)), sql)
    out = TEMPLATE_TOKEN.sub(lambda m: swap(m.group(0), next(g for g in m.groups() if g), m.string[:m.start()]), out)
    return out, resolved


def parsable_for(text: str, dialect: str) -> str:
    """The text as sqlglot reads it in this dialect (ClickHouse syntax it misreads, rewritten for analysis only)."""
    return compat.parsable(text) if dialect == "clickhouse" else text


def to_parsable(sql: str) -> tuple[str, list[str]]:
    """Swap run-time parts for identifiers so a parser accepts the template."""
    holes: list[str] = []

    def hole(m: re.Match) -> str:
        holes.append(m.group(0))
        return f"__qp{len(holes) - 1}__"

    out = PLACEHOLDER.sub(hole, sql)
    out = re.sub(r"%\((\w+)\)s", r"__p_\1__", out)   # pyformat driver params
    out = re.sub(r"(?<![%\w])%s\b", "?", out)
    out = re.sub(r"(?<![\w?])\?(\d+)\b", r"$\1", out)   # SQLite numbered parameters (`?1`): sqlglot reads them as `$1`
    out = re.sub(r"(\$\d+),(?=\$)", r"\1, ", out)   # sqlglot cannot tokenize "$1,$2" without a space
    return out, holes


def _kind_regex(sql: str) -> str:
    m = KIND_RE.match(sql)
    first = (m.group(1) if m else "").upper()
    second = (m.group(2) or "").upper() if m else ""
    if first in ("SELECT", "WITH"):
        return "select"
    if first == "INSERT":
        return "insert"
    if first == "UPDATE":
        return "update"
    if first == "DELETE":
        return "delete"
    if first == "ALTER":
        # ClickHouse mutations put the verb directly after the target.
        # A later ON DELETE / ON UPDATE clause belongs to a foreign key.
        mutation = re.match(rf"ALTER\s+TABLE\s+{_NAME}\s+(?:ON\s+CLUSTER\s+\S+\s+)?(UPDATE|DELETE)\b",
                            sql[m.start(1):], re.I)
        return mutation[2].lower() if mutation else "ddl"
    if first in ("CREATE", "DROP", "TRUNCATE", "RENAME") or (first, second) == ("OPTIMIZE", "TABLE"):
        return "ddl"
    return "other"


def _restore(name: str, holes: list[str]) -> str:
    return re.sub(r"__qp(\d+)__", lambda m: holes[int(m.group(1))] if int(m.group(1)) < len(holes) else m.group(0), name)


def _normalize_text(sql: str) -> str:
    s = re.sub(r"--[^\n]*", " ", sql)
    s = re.sub(r"/\*.*?\*/", " ", s, flags=re.S)
    s = re.sub(r"'(?:[^'\\]|\\.|'')*'", "?", s)
    s = re.sub(r"\b\d+(?:\.\d+)?\b", "?", s)
    s = re.sub(r"\s+", " ", s).strip().rstrip(";")
    return s


def parse_tree(sql: str, engine: str = "") -> tuple[exp.Expression | None, list[str]]:
    """The parsed statement, as `analyze` parses it (run-time parts held as `__qpN__` identifiers, a whole optional
    clause dropped when that is what makes it parse), and the held parts. (None, holes) when no attempt parses."""
    if engine in NON_SQL:
        return None, []
    parsable, holes = to_parsable(sql)
    dialects = [engine] if engine in ("clickhouse", "postgres", "sqlite", "mysql") else ["clickhouse", "postgres"]
    attempts = [(d, parsable) for d in dialects]
    if holes:
        optional = [i for i, h in enumerate(holes) if h.startswith(("«if(", "«or:"))]
        if optional and len(optional) < len(holes):
            attempts += [(d, re.sub(r"__qp(?:%s)__" % "|".join(map(str, optional)), " ", parsable)) for d in dialects]
        attempts += [(d, re.sub(r"(?<=\s)__qp\d+__(?=\s|$)", " ", parsable)) for d in dialects]
    for dialect, text in attempts:
        try:
            tree = next((p for p in sqlglot.parse(parsable_for(text, dialect), read=dialect) if p is not None), None)
        except Exception:   # any parser failure: try the next attempt
            continue
        if tree is not None and not isinstance(tree, exp.Command):
            # run-time parts this attempt left out of the tree: nothing in it says where they were
            tree.meta["dropped_holes"] = len(holes) - len(set(re.findall(r"__qp(\d+)__", text)))
            return tree, holes
    return None, holes


def restore(name: str, holes: list[str]) -> str:
    """Put the held run-time parts back into text a parsed tree printed."""
    return _restore(name, holes)


MONGO_KIND = {"find": "select", "aggregate": "select", "distinct": "select", "count": "select", "insert": "insert",
              "update": "update", "bulkWrite": "update", "delete": "delete", "findAndModify": "update"}


def _mongo(info: SqlInfo, sql: str, in_loop: bool) -> SqlInfo:
    """A MongoDB command as one line of JSON (discover/orm_ts_mongoose.py): its kind and collection, never parsed as SQL."""
    try:
        cmd = json.loads(sql)
    except ValueError:
        cmd = None
    name = next((k for k in MONGO_KIND if isinstance(cmd, dict) and isinstance(cmd.get(k), str)), "")
    info.engine_basis = "package"
    info.parse_ok = bool(name)
    info.kind = "delete" if name == "findAndModify" and cmd.get("remove") is True else MONGO_KIND.get(name, "other")
    info.tables = [cmd[name]] if name else []
    info.flags = ["in_loop"] if in_loop else []
    info.normalized = sql
    info.sql_hash = hashlib.sha1(sql.encode()).hexdigest()[:12]
    info.text_hash = hashlib.sha1(re.sub(r"«[^»]*»", "?", sql).encode()).hexdigest()[:12]
    return info


def analyze(sql: str, engine_hint: str = "", in_loop: bool = False) -> SqlInfo:
    info = SqlInfo()
    info.engine, info.engine_basis = guess_engine(sql, engine_hint)
    if info.engine == "mongodb":
        return _mongo(info, sql, in_loop)
    parsable, holes = to_parsable(sql)
    tree = None
    dialects = [info.engine] if info.engine in ("clickhouse", "postgres", "sqlite", "mysql") else ["clickhouse", "postgres"]
    # A run-time part that stands for a whole optional clause ("... = true «filters» GROUP BY") does not
    # parse as an identifier, so the second attempt drops the run-time parts that follow whitespace.
    attempts = [] if info.engine in NON_SQL else [(d, parsable) for d in dialects]
    if holes and info.engine not in NON_SQL:
        # A conditional part («if(c): AND x = :x», «or: ...») is a whole optional clause: the statement stands
        # without it, while the other run-time parts (a column list, a value) must stay to keep it a statement.
        optional = [i for i, h in enumerate(holes) if h.startswith(("«if(", "«or:"))]
        if optional and len(optional) < len(holes):
            attempts += [(d, re.sub(r"__qp(?:%s)__" % "|".join(map(str, optional)), " ", parsable)) for d in dialects]
        attempts += [(d, re.sub(r"(?<=\s)__qp\d+__(?=\s|$)", " ", parsable)) for d in dialects]
    for dialect, text in attempts:
        try:
            parsed = sqlglot.parse(parsable_for(text, dialect), read=dialect)
            tree = next((p for p in parsed if p is not None), None)
            if tree is not None and not isinstance(tree, exp.Command):
                info.parse_ok = True
                parsable = text
                break
        except Exception:   # sqlglot raises several error types; any failure means "use the fallback"
            tree = None

    flags: set[str] = set()
    if info.parse_ok and tree is not None:
        root = tree.this if isinstance(tree, exp.With) else tree
        if isinstance(tree, (exp.Select, exp.Union, exp.Subquery)) or isinstance(root, (exp.Select, exp.Union)):
            info.kind = "select"
        elif isinstance(tree, exp.Insert):
            info.kind = "insert"
        elif isinstance(tree, exp.Update):
            info.kind = "update"
        elif isinstance(tree, exp.Delete):
            info.kind = "delete"
        elif isinstance(tree, (exp.Create, exp.Alter, exp.Drop, exp.TruncateTable)):
            info.kind = _kind_regex(sql) if isinstance(tree, exp.Alter) else "ddl"
        else:
            info.kind = _kind_regex(sql)
        ctes = {c.alias_or_name for c in tree.find_all(exp.CTE)}
        info.ctes = sorted(ctes)
        seen: list[str] = []
        # `FOR UPDATE OF r` names a table by its alias: the alias is no table of its own
        for t in tree.find_all(exp.Table):
            if not t.name or (t.name in ctes and not t.db):
                continue
            if not t.db and t.find_ancestor(exp.Lock) is not None:
                continue
            name = _restore(".".join(p for p in (t.db, t.name) if p), holes)
            if name not in seen:
                seen.append(name)
        info.tables = seen
        if info.kind == "select":
            for sel in tree.find_all(exp.Select):
                source = sel.args.get("from") or sel.args.get("from_")
                src_table = source.this if source is not None else None
                if isinstance(src_table, exp.Final):
                    src_table = src_table.this
                reads_table = isinstance(src_table, exp.Table) and bool(src_table.name) and src_table.name not in ctes
                if reads_table and any(isinstance(e, exp.Star) or (isinstance(e, exp.Column) and isinstance(e.this, exp.Star)) for e in sel.expressions):
                    flags.add("select_star")
                bounded = sel.args.get("where") or sel.args.get("prewhere") or sel.args.get("limit")
                table_name = src_table.name if reads_table else ""
                hidden_clause = any(f"__qp{i}__" in parsable.split(table_name, 1)[-1] for i in range(len(holes))) if table_name else False
                is_system = reads_table and (src_table.db or "").lower() in ("system", "information_schema")
                if reads_table and not bounded and not hidden_clause and not is_system and not sel.args.get("joins"):
                    flags.add("no_filter")
            if tree.find(exp.Offset):
                flags.add("offset_paging")
            for like in list(tree.find_all(exp.Like)) + list(tree.find_all(exp.ILike)):
                pat = like.expression
                first = pat
                while isinstance(first, (exp.DPipe, exp.Concat)):
                    first = first.this if isinstance(first, exp.DPipe) else (first.expressions[0] if first.expressions else None)
                if isinstance(first, exp.Literal) and first.is_string and first.this.startswith("%"):
                    flags.add("leading_wildcard_like")
        try:
            norm = tree.copy()
            for lit in norm.find_all(exp.Literal):
                lit.replace(exp.Placeholder())
            info.normalized = _restore(norm.sql(dialect=info.engine or None, normalize=True, comments=False), holes)
        except Exception:
            info.normalized = _normalize_text(sql)
    else:
        info.kind = _kind_regex(sql)
        info.tables, info.ctes = fallback_tables(sql)
        info.normalized = _normalize_text(sql)
        if info.kind == "select":
            if re.search(r"\bSELECT\s+(?:DISTINCT\s+)?\*\s+FROM\s+[\w«]", sql, re.I):
                flags.add("select_star")
            if re.search(r"\bOFFSET\b", sql, re.I):
                flags.add("offset_paging")
            if re.search(r"\bI?LIKE\s+(?:'%|concat\('%)", sql, re.I):
                flags.add("leading_wildcard_like")
    if info.kind == "select" and re.search(CH_FINAL, sql, re.I):
        flags.add("final")
    if in_loop:
        flags.add("in_loop")
    info.flags = sorted(flags)
    info.sql_hash = hashlib.sha1(info.normalized.lower().encode()).hexdigest()[:12]
    info.text_hash = hashlib.sha1(_normalize_text(sql).lower().encode()).hexdigest()[:12]
    return info


COMPARISONS = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Like, exp.ILike, exp.In, exp.Between)
EQUALITIES = (exp.EQ, exp.In)
PARAM_NAME = re.compile(r"^__(?:p_\w+|qp\d+)__$")


def _parse_tree(sql: str, engine: str = ""):
    """(tree, dialect) for a statement, or (None, ""): the same attempts as `analyze`, for a template or a normalized log
    text (`?..` is a list the server collapsed)."""
    # `{{name::uuid}}` (a template's value) becomes a named parameter, so two of them with other names stay apart
    text = re.sub(r"\{\{\s*(\w+)[^{}]*\}\}", lambda m: f"__p_{m.group(1)}__", re.sub(r"\?\s*\.\.", "?", sql or ""))
    if engine != "clickhouse":
        # CodeCop's own `{name:type}` parameters (a benchmark candidate on PostgreSQL): only ClickHouse parses them
        text = re.sub(r"\{(\w+)\s*:\s*[^{}]+\}", lambda m: f"__p_{m.group(1)}__", text)
    text, _ = to_parsable(text)
    dialects = [engine] if engine in ("clickhouse", "postgres", "sqlite", "mysql") else ["clickhouse", "postgres"]
    # a run-time part right after another one (`ORDER BY «column» «direction»`) is a keyword or a clause: dropped first;
    # then every run-time part that stands alone between spaces (a whole optional clause)
    attempts = [text, re.sub(r"(?<=__)\s+__qp\d+__", " ", text), re.sub(r"(?<=\s)__qp\d+__(?=\s|$)", " ", text)]
    for dialect in dialects:
        for attempt in attempts:
            try:
                tree = next((p for p in sqlglot.parse(attempt, read=dialect) if p is not None), None)
            except Exception:       # any parser error: try the next form
                tree = None
            if tree is not None and not isinstance(tree, exp.Command):
                return tree, dialect
    return None, ""


def _is_param(node) -> bool:
    return isinstance(node, (exp.Placeholder, exp.Parameter, exp.Literal, exp.Null, exp.Boolean)) or \
        (isinstance(node, exp.Column) and bool(PARAM_NAME.match(node.name or "")))


def normalized_predicate(node, dialect: str = "") -> str:
    """A predicate as text with every value (literal, parameter, run-time part) as `?` and columns unqualified: two
    statements that filter the same columns the same way give the same text, whatever values they are run with."""
    c = node.copy()
    for n in list(c.find_all(exp.Literal, exp.Placeholder, exp.Parameter, exp.Column, exp.Null, exp.Boolean)):
        if _is_param(n):
            n.replace(exp.Var(this="?"))
        elif isinstance(n, exp.Column):
            n.replace(exp.column(n.name))
    try:
        text = c.sql(dialect=dialect or None, normalize=True, comments=False)
    except Exception:       # a node the generator can not write: its plain form
        text = str(c)
    return re.sub(r"\?(?:\s*,\s*\?)+", "?", text)        # a list of values is one value: its length is a parameter too


def conjuncts(node) -> list:
    """The terms of a WHERE (or PREWHERE) condition joined by AND, parentheses removed."""
    if node is None:
        return []
    node = node.this if isinstance(node, (exp.Where, exp.PreWhere)) else node
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, exp.And):
        return conjuncts(node.this) + conjuncts(node.expression)
    return [node]


def _predicate(term, dialect: str) -> dict | None:
    """{column, op, text, equality, wrapped} for a comparison of one column with values; None for anything else."""
    node = term
    negated = False
    if isinstance(node, exp.Not):
        node, negated = node.this, True
    if not isinstance(node, COMPARISONS):
        return None
    left, right = node.this, node.args.get("expression")
    cols = [c for c in left.find_all(exp.Column) if not _is_param(c)] if left is not None else []
    if len({c.name.lower() for c in cols}) != 1:
        return None
    others = [right] if right is not None else []
    others += list(node.args.get("expressions") or []) + [node.args.get(k) for k in ("low", "high") if node.args.get(k) is not None]
    if node.args.get("query") is not None:
        return None         # IN (SELECT ...): a subquery, not a value
    if any(any(not _is_param(c) for c in o.find_all(exp.Column)) for o in others if o is not None):
        return None         # a comparison of two columns
    values = [n for o in others if o is not None for n in o.find_all(exp.Placeholder, exp.Parameter, exp.Literal, exp.Column)]
    return {"column": cols[0].name.lower(), "op": ("not " if negated else "") + type(node).__name__.lower(),
            "text": normalized_predicate(term, dialect), "equality": isinstance(node, EQUALITIES) and not negated,
            "wrapped": not isinstance(left, exp.Column), "qualifier": (cols[0].table or "").lower(),
            # bound to a parameter (a tenant, a window) rather than only to literals the code wrote
            "parameter": any(not isinstance(n, exp.Literal) for n in values)}


def _sources(sel, ctes) -> list[tuple[str, str, bool]]:
    """(table, alias, final) of every table a SELECT reads in its FROM and JOINs (a CTE's name is not a table, unless
    it is qualified with a database)."""
    out = []
    source = sel.args.get("from") or sel.args.get("from_")
    nodes = [source.this] if source is not None else []
    nodes += [j.this for j in sel.args.get("joins") or []]
    for t in nodes:
        final = isinstance(t, exp.Final)
        if final:
            t = t.this
        if isinstance(t, exp.Table) and t.name and (t.db or t.name not in ctes):
            out.append((t.name.lower(), (t.alias or "").lower(), final))
    return out


def scan_filters(sql: str, engine: str = "") -> dict:
    """What each scan of a table filters on, read from the parsed statement (never from its text): the predicates of the
    WHERE and PREWHERE of every SELECT whose FROM is a table, how often each CTE is read, and subqueries written twice.

    {parse_ok, dialect, aggregate, grouped, limit, scans: [{table, final, predicates: [{column, op, text, equality,
    wrapped}]}], cte_reads: {name: {reads, tables}}, repeated_subqueries: [{text, reads, tables}]}. Table names are
    without their database. Templates (`«...»`) and normalized log texts (`?`, `?..`) parse."""
    tree, dialect = _parse_tree(sql, engine)
    out = {"parse_ok": tree is not None, "dialect": dialect, "aggregate": False, "grouped": False, "limit": False,
           "scans": [], "cte_reads": {}, "repeated_subqueries": []}
    if tree is None:
        return out
    ctes = {c.alias_or_name: c for c in tree.find_all(exp.CTE)}
    for sel in tree.find_all(exp.Select):
        sources = _sources(sel, ctes)
        if not sources:
            continue
        preds = [p for p in (_predicate(t, dialect) for t in conjuncts(sel.args.get("prewhere")) + conjuncts(sel.args.get("where"))) if p]
        first = (sel.args.get("from") or sel.args.get("from_"))
        for i, (table, alias, final) in enumerate(sources):
            # a predicate belongs to the table its column is qualified with; an unqualified one to the FROM table
            mine = [p for p in preds if (p["qualifier"] in (table, alias) if p["qualifier"] else i == 0 and first is not None)]
            out["scans"].append({"table": table, "final": final, "predicates": mine})
    root = tree.this if isinstance(tree, exp.With) else tree
    if isinstance(root, exp.Select):
        out["aggregate"] = bool(root.args.get("group")) or any(e.find(exp.AggFunc) for e in root.expressions)
        out["grouped"] = bool(root.args.get("group"))
        out["limit"] = bool(root.args.get("limit"))
    reads: dict[str, int] = {}
    for t in tree.find_all(exp.Table):
        if t.name in ctes and not t.db:
            reads[t.name] = reads.get(t.name, 0) + 1
    for name, n in reads.items():
        inner = sorted({t.name.lower() for t in ctes[name].find_all(exp.Table) if t.name and (t.db or t.name not in ctes)})
        # MATERIALIZED: True, NOT MATERIALIZED: False, neither: None (the engine decides)
        out["cte_reads"][name] = {"reads": n, "tables": inner, "materialized": ctes[name].args.get("materialized")}
    seen: dict[str, list] = {}
    for sq in tree.find_all(exp.Subquery):
        body = sq.this
        if not isinstance(body, (exp.Select, exp.Union)) or not body.find(exp.Table):
            continue
        # the same text with the same values (literals and parameter names kept): written twice, the same rows twice.
        # The same shape with other values (two periods) is two scans, not one read twice.
        try:
            exact = body.sql(dialect=dialect or None, comments=False)
        except Exception:       # a node the generator can not write
            exact = str(body)
        seen.setdefault(exact, []).append(body)
    for _, nodes in seen.items():
        text = normalized_predicate(nodes[0], dialect)
        if len(nodes) >= 2:
            tables = sorted({t.name.lower() for t in nodes[0].find_all(exp.Table) if t.name and t.name not in ctes})
            if tables:
                out["repeated_subqueries"].append({"text": text, "reads": len(nodes), "tables": tables})
    return out


def fingerprint(sql_hash: str, file: str, symbol: str) -> str:
    """Call-site identity: normalized SQL plus enclosing symbol, never the line number."""
    return hashlib.sha1(f"{sql_hash}|{file}|{symbol}".encode()).hexdigest()[:12]


_NAME = r"((?:[\w`\"]+|«[^»]*»)(?:\.(?:[\w`\"]+|«[^»]*»))?)"
WRITE_RE = re.compile(
    rf"\bINSERT\s+(?:OR\s+\w+\s+)?INTO\s+(?:TABLE\s+)?{_NAME}|\bUPDATE\s+(?:ONLY\s+)?{_NAME}\s+SET\b|\bDELETE\s+FROM\s+{_NAME}|"
    rf"\bALTER\s+TABLE\s+{_NAME}\s+(?:ON\s+CLUSTER\s+\S+\s+)?(?:UPDATE|DELETE)\b|\bTRUNCATE\s+(?:TABLE\s+)?{_NAME}|"
    rf"\bMATERIALIZED\s+VIEW\s+(?:IF\s+NOT\s+EXISTS\s+)?\S+\s+(?:ON\s+CLUSTER\s+\S+\s+)?TO\s+{_NAME}|\bMERGE\s+INTO\s+{_NAME}", re.I)


def write_targets(sql: str | None) -> list[str]:
    """Tables a statement changes (INSERT, UPDATE, DELETE, mutations, a materialized view's target).

    Every other table the statement names is read. A statement with a write target and other
    tables (INSERT ... SELECT, a materialized view) moves data from those tables into the target."""
    out: list[str] = []
    for m in WRITE_RE.finditer(sql or ""):
        name = next(g for g in m.groups() if g).replace("`", "").replace('"', "")
        if name.lower() not in NOT_TABLES and name not in out:
            out.append(name)
    return out
