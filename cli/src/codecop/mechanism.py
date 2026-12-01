"""How the SQL of a call site comes to exist: one mechanism class per site, and whether its statement is obtained.

Classes: literal, constant_concat, template_values_only, conditional_fragments, loop_built,
identifier_template, builder_unresolved, across_functions, from_config_db_or_request, query_builder, orm_api,
orm_api_in_loop, orm_raw_fragment, generated_code, sqlfile_loaded_by_code, sqlfile_query, sqlfile_dbt_jinja,
sqlfile_procedure_trigger, sqlfile_migration_ddl; `missed` is the class of a site only the library probes found
(discover/probes.py).

Obtained, per site:
  obtained  SQL text with no run-time part, or run-time parts only in value position (a bind)
  partial   SQL text with a structural run-time part («…» as a clause, identifier or list)
  none      no text (unresolved, handed in as a parameter) or not found by discovery

Discover stores both on every call site (`mechanism`, `obtained`); coverage.py recomputes them for an inventory from
before they existed. Pure text rules, no repository code runs.
"""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

CLASSES = ("literal", "constant_concat", "template_values_only", "conditional_fragments", "loop_built", "identifier_template",
           "builder_unresolved", "across_functions", "from_config_db_or_request", "query_builder", "orm_api", "orm_api_in_loop",
           "orm_raw_fragment", "generated_code", "sqlfile_loaded_by_code", "sqlfile_query", "sqlfile_dbt_jinja",
           "sqlfile_procedure_trigger", "sqlfile_migration_ddl", "missed")
# the words for each class, for tables and the console
LABELS = {
    "literal": "Literal", "constant_concat": "Constant or concatenation", "template_values_only": "Template, values only",
    "conditional_fragments": "Conditional fragments", "identifier_template": "Table or column from a variable",
    "loop_built": "Loop-built lists", "across_functions": "Assembled across functions", "builder_unresolved": "Builder, unresolved",
    "from_config_db_or_request": "From configuration, a database or the request", "query_builder": "Query-builder DSL",
    "orm_api": "ORM model API", "orm_api_in_loop": "ORM call in a loop", "orm_raw_fragment": "ORM raw fragment",
    "generated_code": "Generated code (sqlc, ent)", "sqlfile_query": "SQL file query", "sqlfile_loaded_by_code": "SQL file loaded by code",
    "sqlfile_dbt_jinja": "dbt / Jinja SQL", "sqlfile_procedure_trigger": "Procedure or trigger body",
    "sqlfile_migration_ddl": "Migration DDL", "missed": "Not found by discovery (probe)",
}
OBTAINED = ("obtained", "partial", "none")

PH = re.compile(r"«([^»]*)»")
FRAG_OTHER = re.compile(r"\{\{.*?\}\}|\{%.*?%\}|…", re.S)
VALUE_BEFORE = re.compile(r"(?:=|<>|!=|<=|>=|<|>|\bLIKE|\bILIKE|\bIN\s*\(|\bANY\s*\(|\bLIMIT|\bOFFSET|\bVALUES\s*\(|,|\(|\bBETWEEN|\bAND|\bTHEN|\bELSE|"
                          r"\bSET\s+\w+\s*=|::\w+\s*|\bINTERVAL|'|%)\s*['\"%]*$", re.I)
COND_NAME = re.compile(r"where|filter|cond|clause|predic|criteria|having|extra|suffix|prefix|order|sort|limit|offset|group|join|scope|"
                       r"search|query|sql|stmt|select|cte|with|parts?|fragment|tail|pagination|paging|settings|final", re.I)
LOOP_EXPR = re.compile(r"join\s*\(|\.join|strings\.Repeat|repeat\(|placeholders?|qmarks|\?\s*,|bind_?vars|in_?list|values_?(sql|clause|list|str)|"
                       r"\bcolumns?\b|\bcols?\b|fields|\bkeys\b|set_?clause|updates?\b|rows\b|sep\.|implode|collect", re.I)
IDENT_BEFORE = re.compile(r"(?:\bFROM|\bJOIN|\bINTO|\bUPDATE|\bTABLE(?:\s+IF\s+(?:NOT\s+)?EXISTS)?|\bINDEX|\bON|\bDATABASE|\bSCHEMA|\bVIEW|"
                          r"\bTRUNCATE|\bDESCRIBE|\bEXISTS|\bDICTIONARY|\.|\")\s*[\"`\[]?$", re.I)
# The value helpers of SQL template libraries (a quoted, escaped or typed literal, never SQL text): openpanel-style
# `sql.string(x)` / `sql.uint64(n)` / `sql.array('String', xs)`, `escape(x)`, `escapeLiteral(x)`, `quoteLiteral(x)`.
VALUE_CALL = re.compile(r"^\s*(?:[\w$]+\.)*(?:string|str|u?int(?:8|16|32|64|128|256)?|float(?:32|64)?|number|num|bool(?:ean)?|"
                        r"date(?:time(?:64)?)?|timestamp|uuid|value|val|param|literal|lit|array|escape|escapeLiteral|quoteLiteral|"
                        r"escape_?string|escape_?literal|sqlstring|sqlString)\s*\(", re.I)
IDENT_NAME = re.compile(r"table|tbl|schema|database|\bdb\b|db_?name|relation|column|col_?name|field|index|view|cluster|namespace|tenant|"
                        r"prefix|ident|quote|ref\(|sql\.table|name\b", re.I)


def placeholder_kinds(sql: str) -> Counter:
    """value | identifier | loop | conditional | other, for every «…» of a template."""
    out: Counter = Counter()
    for m in PH.finditer(sql):
        expr = m.group(1)
        before = sql[max(0, m.start() - 60):m.start()]
        after = sql[m.end():m.end() + 3]
        if re.search(r"\b(?:IN|ANY)\s*\(\s*$", before, re.I) and after[:1] == ")":
            out["value"] += 1          # an IN list of values: one shape, any length
        elif VALUE_CALL.match(expr) and not IDENT_BEFORE.search(before) and after[:1] != ".":
            out["value"] += 1          # a typed-literal helper of a SQL template library: `sql.string(x)`, `sql.uint64(n)`
        elif re.search(r"\?[^:]*:|\b(?:AND|WHERE|ORDER BY|GROUP BY|HAVING|JOIN|LIMIT|UNION)\b|\bif\b.*\belse\b|unwrap_or|\.map\(", expr):
            out["conditional"] += 1     # the expression itself chooses or builds a clause
        elif after[:1] == "." or IDENT_BEFORE.search(before) or re.search(r"[\"`]\w*$|\w_$", before):
            out["identifier"] += 1
        elif re.search(r"(?:=|<>|!=|<=|>=|<|>|\bLIMIT|\bOFFSET|\bLIKE|\bILIKE)\s*['%]*$", before, re.I):
            out["value"] += 1
        elif LOOP_EXPR.search(expr) and not re.search(r"=\s*$", before.strip()[-2:] or " "):
            out["loop"] += 1
        elif VALUE_BEFORE.search(before) and not re.search(r"\bAND\s*$|\(\s*$|,\s*$", before, re.I):
            out["value"] += 1
        elif COND_NAME.search(expr):
            out["conditional"] += 1
        elif VALUE_BEFORE.search(before) and re.search(r",\s*$|\(\s*$", before) and not COND_NAME.search(expr):
            out["value"] += 1
        elif IDENT_NAME.search(expr):
            out["identifier"] += 1
        else:
            out["conditional" if re.search(r"\bAND\s*$|\bWHERE\s*$|^\s*$", before, re.I) or m.end() >= len(sql.rstrip()) else "other"] += 1
    return out


QB_LIBS = {"kysely", "drizzle", "jooq", "knex", "squirrel", "goqu", "diesel", "sea_query", "sea-query", "bun", "sqlalchemy_core", "querydsl",
           "jdbi", "sqlx_builder", "exposed"}
GEN_HEAD = re.compile(r"Code generated by (sqlc|ent|entc|sqlboiler|jet|gorm\.io/gen|xo)|This class is generated by jOOQ|@generated|"
                      r"generated by prisma|DO NOT EDIT", re.I)
GEN_PATH = re.compile(r"\.sql\.go$|(^|/)ent/(?!schema/)[^/]+\.go$|(^|/)ent/[^/]+/[^/]+\.go$|/generated/|/gen/|_gen\.go$|\.gen\.go$|"
                      r"/jooq/.*/tables/|\.pb\.go$|/sqlc/|/dbsqlc/|/models_gen")
RAW_ORM = re.compile(r"\btext\(|\.raw\(|RawSQL|\.extra\(|sql`|\$queryRaw|\$executeRaw|Sequelize\.literal|\.whereRaw|\.selectRaw|\.orderByRaw|"
                     r"sql\.raw|literal_column|nativeQuery|createNativeQuery|from_statement|\.Raw\(|\.Exec\(|sql_query|find_by_sql|Arel\.sql|"
                     r"fragment\(", re.I)
FROM_OUTSIDE = re.compile(r"getenv|os\.environ|yaml|\brow\[|record\.|\.get\(['\"](query|sql)|saved_?query|stored_?(query|sql)|user_?(query|sql)|"
                          r"\brequest\.|\breq\.|\bbody\.|\binput\.|\bargs\.|payload|(?:config|settings|cfg|conf)\w*\.\w*(?:sql|query)", re.I)
BUILDER_EXPR = re.compile(r"\.String\(\)|\.build\(|\.to_sql|\.toSql|\.ToSql|into_sql|\.sql\(\)|builder|Builder|\.join\(|\+|format!|Sprintf|f\"|"
                          r"\.format\(|push_str|qb\.|\.as_str\(\)|compile")


class Headers:
    """Reads the first bytes of a file once, to tell generated code by its header. Without a root only the path counts."""

    def __init__(self, root: Path | None):
        self.root = root
        self._cache: dict[str, bool] = {}

    def generated(self, rel: str) -> bool:
        if rel.endswith(".sql"):
            return False
        if GEN_PATH.search(rel) and "/ent/schema/" not in rel and self.root is None:
            return True
        if self.root is None:
            return False
        if rel not in self._cache:
            try:
                with open(self.root / rel, "r", errors="ignore") as f:
                    self._cache[rel] = bool(GEN_HEAD.search(f.read(600)))
            except OSError:
                self._cache[rel] = False
        return self._cache[rel]


def sql_file_class(site: dict) -> str:
    rel = (site.get("file") or "").lower()
    sql = site.get("sql") or ""
    if re.search(r"create\s+(or\s+replace\s+)?(function|procedure|trigger)|\$\$|language\s+plpgsql|\bNEW\.\w+", sql, re.I):
        return "sqlfile_procedure_trigger"
    if "{{" in sql or "{%" in sql or re.search(r"(^|/)(models|macros|snapshots|analyses)/", rel) and re.search(r"dbt|transform|warehouse", rel + " "):
        return "sqlfile_dbt_jinja"
    if site.get("statement") in ("ddl", "other", "unknown") or re.search(
            r"migrat|schema|flyway|liquibase|alembic|changelog|/ddl/|init\.sql|structure\.sql|/up\.sql|/down\.sql|\.up\.sql|\.down\.sql|upgrade|bootstrap", rel):
        return "sqlfile_migration_ddl"
    return "sqlfile_query"


def obtained_of(sql: str) -> str:
    """obtained | partial | none for a statement text."""
    if not (sql or "").strip():
        return "none"
    kinds = placeholder_kinds(sql)
    structural = sum(v for k, v in kinds.items() if k != "value") + len(FRAG_OTHER.findall(sql))
    return "partial" if structural else "obtained"


def classify(site: dict, headers: Headers | None = None) -> tuple[str, str]:
    """(mechanism class, obtained) for one inventory call site."""
    headers = headers or Headers(None)
    res = site.get("resolution")
    sql = site.get("sql") or ""
    got = obtained_of(sql)
    expr = site.get("expr") or ""
    if site.get("kind") == "sql_file" or site.get("language") == "sql":
        c = sql_file_class(site)
        if c == "sqlfile_dbt_jinja" and got == "obtained" and ("{{" in sql or "{%" in sql):
            got = "partial"
        return c, got
    if headers.generated(site.get("file") or ""):
        return "generated_code", got
    if res == "orm":
        lib = ((site.get("orm") or {}).get("library") or "").lower()
        told = (site.get("orm") or {}).get("mechanism")      # a translator that knows its class says so
        if told in CLASSES and told != "missed":
            return ("orm_api_in_loop" if told == "orm_api" and site.get("in_loop") else told), got
        base = "query_builder" if lib in QB_LIBS else "orm_api"
        if RAW_ORM.search(expr):
            return "orm_raw_fragment", got
        if base == "orm_api" and site.get("in_loop"):
            return "orm_api_in_loop", got
        return base, got
    if res == "file":
        return "sqlfile_loaded_by_code", got
    if res == "literal":
        return "literal", got
    if res == "constant":
        return "constant_concat", got
    if res == "template":
        kinds = placeholder_kinds(sql) if sql else Counter()
        if kinds["conditional"] or kinds["other"]:
            return "conditional_fragments", got
        if kinds["loop"]:
            return "loop_built", got
        if kinds["identifier"]:
            return "identifier_template", got
        return "template_values_only", got
    if res == "parameter":
        return "across_functions", got
    if RAW_ORM.search(expr) and re.match(r"\s*&?\s*(?:sa\.|sqlalchemy\.)?text\(|.*\.raw\(|.*sql`", expr):
        return "orm_raw_fragment", got
    if FROM_OUTSIDE.search(expr):
        return "from_config_db_or_request", got
    if BUILDER_EXPR.search(expr):
        return "builder_unresolved", got
    return "across_functions", got


def annotate(sites: list[dict], root: Path | None) -> None:
    """Sets `mechanism` and `obtained` on every call site (discover calls this once, at the end)."""
    headers = Headers(root)
    for s in sites:
        s["mechanism"], s["obtained"] = classify(s, headers)


def of(site: dict) -> tuple[str, str]:
    """The stored class when discover wrote one, else computed now from the text alone."""
    if site.get("mechanism") in CLASSES and site.get("obtained") in OBTAINED:
        return site["mechanism"], site["obtained"]
    return classify(site)
