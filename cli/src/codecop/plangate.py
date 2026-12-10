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
SLOT = re.compile(r"(?<![\w$])\{[A-Za-z_]\w*\}")


def _unquoted(sql: str) -> str:
    from .engines.base import QUOTED
    return QUOTED.sub("''", sql or "")


def _first_line(error: str) -> str:
    text = re.sub(r"^psql:<stdin>:\d+:\s*", "", str(error or "").strip(), flags=re.M)
    m = re.search(r"DB::Exception: (.*?)(?: \(version|$)", text, re.S)
    return re.sub(r"\s+", " ", m.group(1) if m else text.splitlines()[0] if text else "")[:300]


def classify(engine: str, error: str, sql: str, tables_built: set[str]) -> str:
    """One class from CLASSES for the server's error on planning `sql`."""
    text = str(error or "")
    if TEMPLATE.search(sql):
        return "template_text"
    if engine == "clickhouse" and (re.search(r"Syntax error|SYNTAX_ERROR", text) and SLOT.search(_unquoted(sql)) or
                                   (m := re.search(r"Unknown data type family: (\w+)", text)) and re.search(r"\{\w+\s*:\s*" + m.group(1) + r"\s*\}", sql)):
        return "template_text"      # `{name}` or `{name:column}`: a slot the code fills with text, not a query parameter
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


def run(sb, rank: dict, log=lambda msg: None, settings: dict | None = None, fallback=None) -> tuple[dict, dict]:
    """(rank without the statements that do not plan, the gate's record: {checked, planned, failed, by_class, seconds,
    repaired, repairs, results: {finding: {ok, class, reason, error, fingerprint, repairs}}}). Only the baseline pass's
    statements are gated; the agent's candidates and the other kinds' statements go on as before. A statement that does
    not plan gets up to `[baseline] plan_repair_rounds` repairs of the schema or its stand-in values (planrepair.py)."""
    from . import planrepair
    from .engines.clickhouse import SandboxError
    engine = rank.get("engine") or "clickhouse"
    began = time.monotonic()
    gated = [c for c in rank.get("candidates") or [] if is_baseline(c.get("finding")) and c.get("baseline_pass")]
    record = {"checked": 0, "planned": 0, "failed": 0, "by_class": {}, "results": {}, "tables_created": 0, "tables_failed": 0}
    if not gated or engine == "mongodb":
        return rank, record         # MongoDB: no planning without data; a command the server refuses fails its baseline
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
    rounds = planrepair.settings_of(settings)
    fixer = planrepair.Repairer(sb, engine, dict(defs), built, [c.get("baseline_sql") or "" for c in gated], log) if rounds else None
    keep, results = [], {}
    planned_on: dict[str, list[dict]] = {}      # table -> the gated statements that planned on it (a repair must keep them)
    if fixer:
        fixer.fallback = fallback       # the agent, where no rule applies (planagent.py; None under --no-agent)
        fixer.check = lambda bare, joins_only=False: _still_plan(
            sb, engine, [c for c in planned_on.get(bare) or [] if not joins_only or len({_bare(t) for t in c.get("tables") or []}) > 1])
    by_class: dict[str, int] = {}
    by_repair: dict[str, int] = {}
    left: dict[str, int] = {}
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
                error, why = _repair(sb, engine, c, str(e), fixer, rounds, res)
                if error is None:
                    results[c["finding"]] = res
                    record["planned"] += 1
                    keep.append(c)
                    for t in c.get("tables") or []:
                        planned_on.setdefault(fixer.key(t) if fixer else _bare(t), []).append(c)
                    for r in res["repairs"]:
                        by_repair[r["kind"]] = by_repair.get(r["kind"], 0) + 1
                    continue
                cls = classify(engine, error, c["baseline_sql"], built)
                if cls in ("stand_in_type", "other", "function") and _retry(sb, engine, c):
                    res["retyped"] = True
                    results[c["finding"]] = res
                    record["planned"] += 1
                    keep.append(c)
                    continue
                if why:
                    res["repair_left"] = why
                    left[why] = left.get(why, 0) + 1
                res.update(ok=False, reason="table_not_pulled" if cls == "table_not_pulled" else "does_not_plan",
                           error=_first_line(error), **{"class": cls})
        results[c["finding"]] = res
        if res["ok"]:
            record["planned"] += 1
            keep.append(c)
            for t in c.get("tables") or []:
                planned_on.setdefault(fixer.key(t) if fixer else _bare(t), []).append(c)
        else:
            record["failed"] += 1
            by_class[res["class"]] = by_class.get(res["class"], 0) + 1
    for name in created + (list(fixer.copies) if fixer else []):
        _drop(sb, engine, name)
    definitions = fixer.definitions(rank.get("table_definitions") or []) if fixer else list(rank.get("table_definitions") or [])
    if fixer and (fixer.notes or fixer.copies):
        named = {t for c in keep for t in c.get("tables") or []}
        definitions = [d for d in definitions if not d.get("copy_of") or d["name"] in named]
        _label_repaired(keep, fixer)
    used_after = {_bare(t) for c in keep for t in c.get("tables") or []}
    used_gated = {_bare(t) for c in gated for t in c.get("tables") or []}
    out = {**rank, "candidates": keep,
           "table_definitions": [d for d in definitions if _bare(d["name"]) in used_after or _bare(d["name"]) not in used_gated]}
    repaired = sum(1 for r in results.values() if r.get("ok") and r.get("repairs"))
    record.update(by_class=dict(sorted(by_class.items(), key=lambda x: -x[1])), results=results, seconds=round(time.monotonic() - began, 1),
                  repaired=repaired, repairs=dict(sorted(by_repair.items(), key=lambda x: -x[1])),
                  repair_left=dict(sorted(left.items(), key=lambda x: -x[1])), repair_rounds=rounds)
    if fixer and getattr(fallback, "stats", None) is not None:
        record["agent"] = {**fallback.stats, "spent_usd": round(fallback.stats["spent_usd"], 4)}
    log(f"plan gate: {record['planned']} of {record['checked']} statements plan on the sandbox schema"
        + (f" ({repaired} after a repair of the assembled schema or a stand-in)" if repaired else "")
        + (f"; not planned: " + ", ".join(f"{k} {v}" for k, v in record["by_class"].items()) if by_class else "")
        + f" ({record['seconds']:.0f} s)")
    return out, record


def _repair(sb, engine: str, cand: dict, error: str, fixer, rounds: int, res: dict) -> tuple[str | None, str]:
    """Up to `rounds` repairs (planrepair.Repairer.one), each followed by a new plan. (None, "") once it plans, else
    (the last error, why the repairs stopped: no_rule / did_not_help / rounds_used / off). The repairs are kept on
    `res` either way; a candidate's stand-in changes stay on it (the bench runs what was planned)."""
    if fixer is None:
        return error, "off"
    res["repairs"] = []
    mark = fixer.mark()
    error, why = _rounds(sb, engine, cand, error, fixer, rounds, res)
    if error is not None and res["repairs"]:
        fixer.restore(mark)         # not planned in the end: its schema repairs are not kept (stand-in changes go with it)
        res["repairs_tried"] = res.pop("repairs")
    if error is not None and "sql_as_found" in cand:
        cand["baseline_sql"] = cand.pop("sql_as_found")       # the agent's completed text did not plan: not kept
        if cand.get("sql_from") == "agent":
            cand.pop("sql_from")
    return error, why


def _rounds(sb, engine: str, cand: dict, error: str, fixer, rounds: int, res: dict) -> tuple[str | None, str]:
    for _ in range(rounds):
        rep = fixer.one(cand, error)
        if rep is None:
            return error, "no_rule"
        if any(r.get("detail") == rep.get("detail") for r in res["repairs"]):
            fixer.undo(rep)         # a repair made before: two rules undoing each other, no way forward
            return error, "did_not_help"
        res["repairs"].append(rep)
        if rep["kind"] == "table_copy" and rep["table"] not in (cand.get("tables") or []):
            cand["tables"] = list(cand.get("tables") or []) + [rep["table"]]       # the bench builds it there too
        try:
            sb.execute(_plan_sql(engine, cand["baseline_sql"]), cand.get("params") or {})
            return None, ""
        except Exception as e:      # noqa: BLE001 -- a QueryError: the next round reads it
            if type(e).__name__ != "QueryError":
                raise
            if _first_line(str(e)) == _first_line(error):
                fixer.undo(rep)
                res["repairs"].pop()
                return str(e), "did_not_help"
            error = str(e)
    return error, "rounds_used"


def _still_plan(sb, engine: str, cands: list[dict]) -> bool:
    for c in cands:
        try:
            sb.execute(_plan_sql(engine, c["baseline_sql"]), c.get("params") or {})
        except Exception as e:      # noqa: BLE001
            if type(e).__name__ != "QueryError":
                raise
            return False
    return True


def _label_repaired(cands: list[dict], fixer) -> None:
    """A candidate that reads a table a repair changed (or names a copy built in another database) says so: the
    table is assembled, its finding never a claim about production's table."""
    changed = set(fixer.notes)
    for c in cands:
        hit = [t for t in c.get("tables") or [] if fixer.key(t) in changed]
        if hit:
            c["repaired_tables"] = hit
            c.setdefault("assumptions", []).append(
                "table(s) " + ", ".join(hit) + " repaired by the plan gate (" + "; ".join(n for t in hit for n in fixer.notes.get(fixer.key(t), []))[:300]
                + "): assembled, not production's definition")

