"""The plan gate: every statement of the baseline pass planned, not run, against the sandbox schema before any data is
loaded.

In the bench's sandbox, before the first load: each table the pass's statements read is created empty from its
definition (a table already loaded in a kept sandbox is used as it is), then each statement is planned with its
parameters (PostgreSQL `EXPLAIN`, ClickHouse `EXPLAIN PLAN`, SQLite `EXPLAIN QUERY PLAN`). Nothing is executed and
no row is read. A statement that does not plan is taken out of the run, with a typed reason (`class`):

  table_not_pulled         a table it reads is not in the pulled catalog nor in the repository's schema
  table_in_other_database  it names a database (or schema) the sandbox has no table of
  table_build              its table's definition could not be built
  column                   a column it reads is not in the table's definition
  function                 a function the sandbox server does not have
  piece                    not a whole statement (a fragment of a longer one: syntax error at its start or end)
  template_text            text of a template that was never rendered (`{{`, `${`, `%(`)
  stand_in_type            a parameter's stand-in value or type does not fit where it is used
  other                    anything else; the server's first line is kept

The empty tables the gate created are dropped again, so the bench builds them as it always does. Results are keyed
by a fingerprint of the statement and its definitions (baseline.json `gate`): a later run with the same text and
definitions does not plan it again to know it fails.
"""

from __future__ import annotations

import re
import time

from .baseline import _bare, is_baseline

CLASSES = ("table_not_pulled", "table_in_other_database", "table_build", "column", "function", "piece", "template_text",
           "stand_in_type", "other")
PG_PATTERNS = [
    (re.compile(r'relation "([^"]+)" does not exist', re.I), "table"),
    (re.compile(r'schema "([^"]+)" does not exist', re.I), "table_in_other_database"),
    (re.compile(r"column .* does not exist|missing FROM-clause entry|column reference .* is ambiguous", re.I), "column"),
    (re.compile(r"function .* does not exist|operator does not exist", re.I), "function_or_type"),
    (re.compile(r"invalid input syntax|could not determine data type|is of type .* but expression is of type|cannot cast|"
                r"malformed array literal|invalid input value|out of range|argument of .* must be type", re.I), "stand_in_type"),
    (re.compile(r"syntax error at end of input|syntax error at or near", re.I), "syntax"),
]
CH_PATTERNS = [
    (re.compile(r"UNKNOWN_DATABASE|Database \S+ does(?: not|n't) exist", re.I), "table_in_other_database"),
    (re.compile(r"UNKNOWN_TABLE|Table \S+ does(?: not|n't) exist", re.I), "table"),
    (re.compile(r"UNKNOWN_IDENTIFIER|NO_SUCH_COLUMN|THERE_IS_NO_COLUMN|Missing columns|Unknown expression identifier|"
                r"UNKNOWN_COMPOUND_IDENTIFIER|AMBIGUOUS_", re.I), "column"),
    (re.compile(r"UNKNOWN_FUNCTION|UNKNOWN_AGGREGATE_FUNCTION", re.I), "function"),
    (re.compile(r"TYPE_MISMATCH|ILLEGAL_TYPE_OF_ARGUMENT|CANNOT_PARSE|CANNOT_CONVERT|NO_COMMON_TYPE|BAD_QUERY_PARAMETER|"
                r"UNKNOWN_QUERY_PARAMETER|CANNOT_READ_ARRAY|ILLEGAL_COLUMN|BAD_ARGUMENTS|Cannot parse|Illegal type", re.I), "stand_in_type"),
    (re.compile(r"SYNTAX_ERROR|Syntax error", re.I), "syntax"),
]
TEMPLATE = re.compile(r"\{\{|\{%|\$\{|%\(\w+\)s|«")


def _first_line(error: str) -> str:
    text = re.sub(r"^psql:<stdin>:\d+:\s*", "", str(error or "").strip(), flags=re.M)
    m = re.search(r"DB::Exception: (.*?)(?: \(version|$)", text, re.S)
    return re.sub(r"\s+", " ", m.group(1) if m else text.splitlines()[0] if text else "")[:300]


def classify(engine: str, error: str, sql: str, tables_built: set[str]) -> str:
    """One class from CLASSES for the server's error on planning `sql`."""
    text = str(error or "")
    if TEMPLATE.search(sql):
        return "template_text"
    for pat, kind in (CH_PATTERNS if engine == "clickhouse" else PG_PATTERNS):
        m = pat.search(text)
        if not m:
            continue
        if kind == "table":
            name = (m.group(1) if m.groups() else "") or ""
            if "." in name and _bare(name) in tables_built:
                return "table_in_other_database"
            return "table_not_pulled"
        if kind == "function_or_type":
            return "stand_in_type" if re.search(r"operator does not exist|unknown|text|character varying", text, re.I) and \
                re.search(r"\{\w+:", sql) else "function"
        if kind == "syntax":
            return "piece" if _looks_like_piece(sql) else "other"
        return kind
    if re.search(r"no such table", text, re.I):
        return "table_not_pulled"
    if re.search(r"no such column", text, re.I):
        return "column"
    if re.search(r"no such function", text, re.I):
        return "function"
    if re.search(r"syntax error|incomplete input", text, re.I):
        return "piece" if _looks_like_piece(sql) else "other"
    return "other"


def _looks_like_piece(sql: str) -> bool:
    """A fragment of a longer statement: it starts or ends where no statement does (a clause, an operator, an open paren)."""
    s = re.sub(r"--[^\n]*", "", sql or "").strip()
    if not s:
        return True
    head = s.split(None, 1)[0].upper()
    if head not in ("SELECT", "WITH", "(", "VALUES", "TABLE", "EXPLAIN", "SHOW", "DESCRIBE"):
        return True
    if re.search(r"(?:\bAND|\bOR|\bWHERE|\bON|,|\(|=|\bJOIN|\bFROM|\bBY)\s*$", s, re.I):
        return True
    return s.count("(") != s.count(")")


def _plan_sql(engine: str, sql: str) -> str:
    sql = sql.strip().rstrip(";")
    sql = re.sub(r"\s+FORMAT\s+\w+\s*$", "", sql, flags=re.I) if engine == "clickhouse" else sql
    if engine == "clickhouse":
        # the sandbox is one node: `ON CLUSTER '{cluster}'` and cluster table functions name a cluster it has not
        sql = re.sub(r"\s+ON\s+CLUSTER\s+(?:'[^']*'|`[^`]*`|\{\w+\}|\w+)", "", sql, flags=re.I)
        sql = re.sub(r"\bcluster(?:AllReplicas)?\(\s*'[^']*'\s*,\s*([\w`.]+)(?:\s*,\s*([\w`]+))?\s*\)",
                     lambda m: m.group(1) + ("." + m.group(2) if m.group(2) else ""), sql)
        return "EXPLAIN PLAN " + sql
    if engine == "sqlite":
        return "EXPLAIN QUERY PLAN " + sql
    return "EXPLAIN " + sql


ALTERNATIVES = {
    # (type, value) a stand-in parameter is tried with, in order, when the statement does not plan with the first
    # ("qopt": a neutral text value kept from before the rename, formerly qopt)
    "clickhouse": [("UUID", "00000000-0000-4000-8000-000000000001"), ("Int64", 1), ("DateTime", "2026-01-01 00:00:00"),
                   ("Date", "2026-01-01"), ("Array(String)", "['qopt']"), ("Float64", 1), ("String", "qopt")],
    "postgres": [("uuid", "00000000-0000-4000-8000-000000000001"), ("bigint", 1), ("timestamptz", "2026-01-01 00:00:00"),
                 ("date", "2026-01-01"), ("text[]", "{qopt}"), ("jsonb", "{}"), ("boolean", "true"), ("text", "qopt")],
}


def _retry(sb, engine: str, cand: dict) -> bool:
    """A statement refused for a parameter's type: its stand-in parameters (then every parameter that is not a LIMIT)
    are tried with each type of ALTERNATIVES in turn. The first that plans is kept on the candidate (its text and
    values), so the bench runs what was planned. True when one planned."""
    ops = cand.get("param_ops") or {}
    order = [[n for n, o in ops.items() if o == "stand_in"], [n for n, o in ops.items() if o not in ("limit", "offset", "interval")]]
    for names in order:
        if not names:
            continue
        for typ, value in ALTERNATIVES.get(engine, []):
            sql = cand["baseline_sql"]
            for n in names:
                sql = re.sub(r"\{" + re.escape(n) + r"\s*:[^{}]+\}", "{" + n + ":" + typ + "}", sql)
            params = {**(cand.get("params") or {}), **{n: value for n in names}}
            try:
                sb.execute(_plan_sql(engine, sql), params)
            except Exception:       # noqa: BLE001 -- not this type either
                continue
            cand["baseline_sql"], cand["params"] = sql, params
            cand.setdefault("assumptions", []).append(f"parameter(s) {', '.join(names)} planned as {typ} (the plan gate's stand-in)")
            return True
    return False


def _drop(sb, engine: str, name: str) -> None:
    try:
        if engine == "clickhouse":
            sb.release([name])
        elif engine == "postgres":
            sb.execute(f"DROP TABLE IF EXISTS {sb._q(name)} CASCADE")
        else:
            sb.execute(f'DROP TABLE IF EXISTS "{name.replace(chr(34), "").split(".")[-1]}"')
    except Exception:       # noqa: BLE001 -- an empty table left behind is rebuilt by the bench's own create_table
        pass


def run(sb, rank: dict, log=lambda msg: None) -> tuple[dict, dict]:
    """(rank without the statements that do not plan, the gate's record: {checked, planned, failed, by_class, seconds,
    results: {finding: {ok, class, reason, error, fingerprint}}}). Only the baseline pass's statements are gated; the
    agent's candidates and the other kinds' statements go on as before."""
    from .engines.clickhouse import SandboxError
    engine = rank.get("engine") or "clickhouse"
    began = time.monotonic()
    gated = [c for c in rank.get("candidates") or [] if is_baseline(c.get("finding")) and c.get("baseline_pass")]
    record = {"checked": 0, "planned": 0, "failed": 0, "by_class": {}, "results": {}, "tables_created": 0, "tables_failed": 0}
    if not gated:
        return rank, record
    defs = {_bare(d["name"]): d for d in rank.get("table_definitions") or []}
    loaded = set((getattr(sb, "loaded", None) or {}).keys())
    loaded_bare = {_bare(n) for n in loaded}
    want = sorted({_bare(t) for c in gated for t in c.get("tables") or []})
    created, failed_tables = [], {}
    for t in want:
        d = defs.get(t)
        if d is None:
            failed_tables[t] = "no definition"
            continue
        if t in loaded_bare:
            continue                # loaded by an earlier pass of this scan: planned against as it is
        try:
            sb.create_table(d)
            created.append(d["name"])
        except SandboxError as e:
            if type(e).__name__ != "QueryError":
                raise
            failed_tables[t] = _first_line(str(e))
    record["tables_created"], record["tables_failed"] = len(created), len(failed_tables)
    built = {_bare(n) for n in created} | loaded_bare
    keep, results = [], {}
    by_class: dict[str, int] = {}
    gated_ids = {id(c) for c in gated}
    for c in rank.get("candidates") or []:
        if id(c) not in gated_ids:
            keep.append(c)
            continue
        record["checked"] += 1
        bad = [t for t in (_bare(x) for x in c.get("tables") or []) if t in failed_tables]
        res = {"fingerprint": c.get("gate_fingerprint") or "", "ok": True}
        if bad:
            res.update(ok=False, reason="does_not_plan", **{"class": "table_build"},
                       error=f"{bad[0]}: {failed_tables[bad[0]]}"[:300])
        else:
            try:
                sb.execute(_plan_sql(engine, c["baseline_sql"]), c.get("params") or {})
            except SandboxError as e:
                if type(e).__name__ != "QueryError":
                    raise
                cls = classify(engine, str(e), c["baseline_sql"], built)
                if cls in ("stand_in_type", "other", "function") and _retry(sb, engine, c):
                    res["retyped"] = True
                    results[c["finding"]] = res
                    record["planned"] += 1
                    keep.append(c)
                    continue
                res.update(ok=False, reason="table_not_pulled" if cls == "table_not_pulled" else "does_not_plan",
                           error=_first_line(str(e)), **{"class": cls})
        results[c["finding"]] = res
        if res["ok"]:
            record["planned"] += 1
            keep.append(c)
        else:
            record["failed"] += 1
            by_class[res["class"]] = by_class.get(res["class"], 0) + 1
    for name in created:
        _drop(sb, engine, name)
    used_after = {_bare(t) for c in keep for t in c.get("tables") or []}
    used_gated = {_bare(t) for c in gated for t in c.get("tables") or []}
    out = {**rank, "candidates": keep,
           "table_definitions": [d for d in rank.get("table_definitions") or [] if _bare(d["name"]) in used_after or _bare(d["name"]) not in used_gated]}
    record.update(by_class=dict(sorted(by_class.items(), key=lambda x: -x[1])), results=results, seconds=round(time.monotonic() - began, 1))
    log(f"plan gate: {record['planned']} of {record['checked']} statements plan on the sandbox schema"
        + (f"; not planned: " + ", ".join(f"{k} {v}" for k, v in record["by_class"].items()) if by_class else "")
        + f" ({record['seconds']:.0f} s)")
    return out, record
