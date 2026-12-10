"""Values a text column holds, read from the code and the schema instead of made up.

A generated `status_1` is a value the code never passes: a statement bound with it misses a partial index whose predicate
names the real values (`WHERE status IN ('queued', 'running')`), and data spread over `status_0..status_19` evenly says
nothing of where production's rows sit. What the repository says, strongest first:

  where      a literal the code compares the column with in a statement's filter (`status = 'queued'`,
             `state IN ('a', 'b')`), counted over the table's statements outside tests
  predicate  a partial index's predicate on the column (`CREATE INDEX ... WHERE status IN (...)`)
  check      a CHECK list or any other DDL literal of the column (`CHECK (status IN (...))`), fixtures' DDL included
  set        a value the code writes (`SET status = 'done'`): part of the column's values, never a parameter's

`for_parameter` gives a parameter its value from the first three, in that order; `domain` is every value seen, for the
generated data. A status-like column (`status`, `state`, `phase`) whose values include terminal ones (done, failed,
cancelled ...) is generated with most rows terminal ([baseline] terminal_share), as production keeps them: the rows still
in flight are few. When no terminal value can be read the spread stays even, and an index that walks an order to find the
in-flight rows is not judged on it (advisor.depends_on_state_share). Nothing here needs a database.
"""

from __future__ import annotations

import re
from collections import Counter

STATUS_NAME = re.compile(r"(?:^|_)(?:status|state|phase)$", re.I)
TERMINAL = re.compile(r"^(?:done|complete|completed|succeeded|success|successful|finished|failed|failure|errored|error|"
                      r"cancell?ed|aborted|expired|closed|deleted|archived|rejected|resolved|skipped|timed_?out|timeout|"
                      r"stopped|terminated|incomplete|partial|superseded|dismissed|declined|refunded|settled|dead|"
                      r"discarded|abandoned|invalid|revoked|exhausted|ended|processed|delivered|sent|published)$", re.I)
_LIT = r"'((?:[^'\n]|'')(?:[^'\n]|''){0,59})'"
_COL = r"""(?<![\w.])(?:\w+\.)?[`"\[]?(\w+)[`"\]]?"""      # `status`, `r.status` (an alias's column is the column)
EQ = re.compile(_COL + r"\s*(?:=|==)\s*" + _LIT, re.I)
IN = re.compile(_COL + r"""\s+IN\s*\(((?:\s*'[^'\n]{1,60}'\s*,?)+)\)""", re.I)
ANY_ARRAY = re.compile(r"\(?" + _COL + r"""\)?(?:::\w+)?\s*=\s*ANY\s*\(\s*\(?\s*ARRAY\s*\[((?:\s*'[^'\n]{1,60}'(?:::[\w ]+)?\s*,?)+)\]""", re.I)
# `SET status = CASE WHEN .. THEN 'cancelled' ELSE 'done' END`: every value the CASE can write
CASE_SET = re.compile(_COL + r"\s*=\s*CASE\b(.*?)\bEND\b", re.I | re.S)
DDL_TARGET = re.compile(r"^\s*(?:CREATE\s+(?:UNIQUE\s+)?INDEX\b[^;]*?\bON\s+(?:ONLY\s+)?|(?:CREATE|ALTER)\s+(?:\w+\s+)*?TABLE\s+"
                        r"(?:IF\s+(?:NOT\s+)?EXISTS\s+)?(?:ONLY\s+)?)([`\"\w.]+)", re.I | re.S)
SET_PART = re.compile(r"\bSET\b(.*?)(?=\bWHERE\b|\bRETURNING\b|\bFROM\b|$)", re.I | re.S)
INDEX_DDL = re.compile(r"^\s*CREATE\s+(?:UNIQUE\s+)?INDEX\b", re.I)
DDL = re.compile(r"^\s*(?:CREATE|ALTER)\b", re.I)
DEFAULTS = {"terminal_share": 0.9}
_CACHE: dict[tuple, dict] = {}


def _bare(name: str) -> str:
    return re.sub(r"[`\"\[\]]", "", str(name or "")).split(".")[-1].lower()


def _literals(text: str) -> list[tuple[str, str]]:
    out = []
    for m in CASE_SET.finditer(text):
        out += [(m.group(1).lower(), v) for v in re.findall(r"\b(?:THEN|ELSE)\s+'([^'\n]{1,60})'", m.group(2), re.I)]
    for m in EQ.finditer(text):
        out.append((m.group(1).lower(), m.group(2).replace("''", "'")))
    for rx in (IN, ANY_ARRAY):
        for m in rx.finditer(text):
            out += [(m.group(1).lower(), v) for v in re.findall(r"'([^'\n]{1,60})'", m.group(2))]
    return out


def index(inventory: dict | None, engine: str) -> dict[tuple[str, str], dict[str, Counter]]:
    """(bare table, column) -> {where, predicate, check, set: Counter(value)}; built once per inventory and engine."""
    key = (id(inventory), engine, len((inventory or {}).get("call_sites") or []))
    if key in _CACHE:
        return _CACHE[key]
    out: dict[tuple[str, str], dict[str, Counter]] = {}

    def add(table: str, col: str, value: str, where: str) -> None:
        out.setdefault((table, col), {"where": Counter(), "predicate": Counter(), "check": Counter(), "set": Counter()})[where][value] += 1

    for s in (inventory or {}).get("call_sites") or []:
        sql = s.get("sql") or ""
        if (s.get("engine") or "") not in (engine, "") or "'" not in sql or "«" in sql:
            continue
        tables = {_bare(t) for t in s.get("tables") or [] if t}
        ddl = bool(DDL.match(sql))
        if ddl:             # a CHECK list or an index predicate is of the table the statement creates or alters, not of one it references
            m = DDL_TARGET.match(sql)
            tables = {_bare(m.group(1))} if m else set()
        if not tables:
            continue
        if s.get("is_test") and not ddl:
            continue            # a test's own rows; its fixtures' DDL (CHECK lists, index predicates) is still the schema
        sets = " ".join(m.group(1) for m in SET_PART.finditer(sql)) if not ddl else ""
        rest = SET_PART.sub(" ", sql) if sets else sql
        kind = ("predicate" if INDEX_DDL.match(sql) else "check") if ddl else "where"
        for col, v in _literals(rest):
            for t in tables:
                add(t, col, v, kind)
        for col, v in _literals(sets):
            for t in tables:
                add(t, col, v, "set")
    for t in (inventory or {}).get("tables") or []:
        for ix in t.get("indexes") or []:
            for col, v in _literals(ix.get("where") or ""):
                add(_bare(t.get("name")), col, v, "predicate")
    _CACHE.clear()
    _CACHE[key] = out
    return out


def for_parameter(inventory: dict | None, engine: str, table: str, column: str) -> list[str]:
    """The values a parameter compared with this column is given, best first: the code's own filter literals, then a
    partial index's predicate, then the schema's CHECK lists. [] when the repository names none."""
    got = index(inventory, engine).get((_bare(table), str(column or "").lower()))
    if not got:
        return []
    out: list[str] = []
    for where in ("where", "predicate", "check"):
        out += [v for v, _ in got[where].most_common() if v not in out]
    return out


def domain(inventory: dict | None, engine: str, table: str, column: str) -> list[str]:
    """Every value the repository names for the column (filters, predicates, CHECK lists, values it writes)."""
    got = index(inventory, engine).get((_bare(table), str(column or "").lower()))
    if not got:
        return []
    out: list[str] = []
    for where in ("where", "predicate", "check", "set"):
        out += [v for v, _ in got[where].most_common() if v not in out]
    return out


def status_like(column: str) -> bool:
    return bool(STATUS_NAME.search(str(column or "")))


def terminal(values: list[str]) -> list[str]:
    return [v for v in values if TERMINAL.match(str(v).strip())]


def weighted(column: str, values: list[str], settings: dict | None = None) -> tuple[list[dict], str]:
    """Categorical values for the generator and the words for its basis. A status-like column with terminal and in-flight
    values read from the repository: `terminal_share` of the rows terminal, the rest in flight; otherwise even."""
    cfg = {**DEFAULTS, **(settings or {})}
    done = terminal(values) if status_like(column) else []
    live = [v for v in values if v not in done]
    if done and live:
        share = min(max(float(cfg["terminal_share"]), 0.0), 1.0)
        return ([{"value": v, "weight": round(share / len(done), 6)} for v in done]
                + [{"value": v, "weight": round((1 - share) / len(live), 6)} for v in live],
                f"the values the repository names; {share:.0%} of rows in its terminal states ({', '.join(done[:4])}), "
                "as production keeps finished rows (setting [baseline] terminal_share)")
    return [{"value": v, "weight": 1} for v in values], "the values the repository names, spread evenly"
