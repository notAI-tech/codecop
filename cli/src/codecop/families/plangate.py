"""Does each variant plan? PREPARE (PostgreSQL) or EXPLAIN PLAN (ClickHouse) against an empty sandbox schema.

Nothing is executed and no rows exist: the schema is the pulled catalog's tables (and, for PostgreSQL, the tables the
repository's own migrations define), created in a sandbox started by the existing engines (engines/postgres.py,
engines/clickhouse.py: the same containers, labels and limits as a benchmark). Binds of every style become typed
parameters (PostgreSQL `$n`) or stand-in values (ClickHouse), tried in a fixed order when a stand-in has the wrong type.

The plan gate of the baseline pass (plangate.py) is the one the baseline pass uses; this one answers the family's own question, "is this
variant a statement", and writes families_plan.json: {variants: {variant_id: {parsed, planned, error}}}.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import sqlglot

STR = re.compile(r"'(?:[^']|'')*'")
CH_STANDINS = ("NULL", "''", "0", "'2026-01-01 00:00:00'", "'00000000-0000-0000-0000-000000000000'")
CH_RETRY = re.compile(r"NULL|array|Cannot (convert|parse)|ILLEGAL_TYPE|TYPE_MISMATCH|Illegal type|parse|CANNOT_")


def _outside_strings(sql: str, fn) -> str:
    out, last = [], 0
    for m in STR.finditer(sql):
        out.append(fn(sql[last:m.start()]))
        out.append(m.group(0))
        last = m.end()
    out.append(fn(sql[last:]))
    return "".join(out)


def kind(sql: str) -> str:
    m = re.match(r"\s*(?:--[^\n]*\n\s*|/\*.*?\*/\s*)*\(?\s*(\w+)", sql or "", re.S)
    w = (m.group(1) if m else "").upper()
    return {"SELECT": "select", "WITH": "select", "INSERT": "insert", "UPDATE": "update", "DELETE": "delete"}.get(w, "other")


def pg_binds(sql: str) -> str:
    """Every bind style as $n: `$n`, `@{name}`, `%(name)s`, `:name`, `@name`, `{name:Type}`, `%s`, `?`."""
    n = [0]
    for m in re.finditer(r"\$(\d+)", _outside_strings(sql, lambda s: s)):
        n[0] = max(n[0], int(m.group(1)))
    other = n[0] > 0 or bool(re.search(r"@\{\w+\}|%\(\w+\)s|%s", sql))     # with $n or named binds, `?` is the jsonb operator
    names: dict[str, int] = {}

    def named(key: str) -> str:
        if key not in names:
            n[0] += 1
            names[key] = n[0]
        return f"${names[key]}"

    def anon(_m) -> str:
        n[0] += 1
        return f"${n[0]}"

    def fn(s: str) -> str:
        s = re.sub(r"@\{(\w+)\}", lambda m: named(m.group(1)), s)
        s = re.sub(r"%\((\w+)\)s", lambda m: named(m.group(1)), s)
        s = re.sub(r"(?<![:\w]):(\w+)\b(?!:)", lambda m: named(m.group(1)) if not m.group(1).isdigit() else m.group(0), s)
        s = re.sub(r"@(\w+)\b", lambda m: named(m.group(1)), s)
        s = re.sub(r"\{(\w+):\w[^}]*\}", lambda m: named(m.group(1)), s)
        s = re.sub(r"%s", anon, s)
        if not other:
            s = re.sub(r"(?<![?\w@#-])\?(?![?|&])", anon, s)
        return s
    return _outside_strings(sql, fn)


def ch_binds(sql: str, stand: str = "NULL") -> str:
    def fn(s: str) -> str:
        if stand != "NULL":
            s = re.sub(r"\b(has|hasAny|hasAll|arrayJoin|arrayExists|length|arrayMap|indexOf)\(\s*(\?|\{\w+:\w[^}]*\}|@\w+|\$\d+)", r"\1([]", s)
            s = re.sub(r"\bARRAY JOIN\s+(\?|\{\w+:\w[^}]*\}|@\w+|\$\d+)", r"ARRAY JOIN []", s, flags=re.I)
        s = re.sub(r"\b(LIMIT|OFFSET)\s+(\?|\{\w+:\w[^}]*\}|@\w+|\$\d+|%\(\w+\)s|%s)", r"\1 10", s, flags=re.I)
        s = re.sub(r"\bIN\s+(\?|\{\w+:\w[^}]*\}|@\w+|\$\d+|%\(\w+\)s|%s)", r"IN (NULL)", s, flags=re.I)

        def typed(m: re.Match) -> str:
            t = m.group(1)
            if t.startswith("Array"):
                return "[]"
            if t.startswith(("Nullable", "Map", "Identifier", "Tuple", "LowCardinality")):
                return "NULL"
            if stand == "NULL":
                return f"CAST(NULL AS Nullable({t}))"
            return {"S": "''", "U": "0", "I": "0", "F": "0", "D": "toDateTime('2026-01-01 00:00:00')"}.get(t[0], "''")
        s = re.sub(r"\{\w+:(\w[^}]*)\}", typed, s)
        s = re.sub(r"\b(LIMIT|OFFSET)\s+:\w+", r"\1 10", s, flags=re.I)
        s = re.sub(r"\bIN\s*\(\s*:\w+\s*\)", r"IN (NULL)", s, flags=re.I)
        s = re.sub(r"(?<![:\w]):[A-Za-z_]\w*\b(?!:)", stand, s)
        s = re.sub(r"%\(\w+\)s|%s|@\w+\b|\$\d+", stand, s)
        s = re.sub(r"(?<![?\w])\?\?", stand, s)
        s = re.sub(r"(?<![?\w])\?(?!\?)", stand, s)
        return s
    return _outside_strings(sql, fn)


def parses(sql: str, engine: str) -> bool:
    try:
        sqlglot.parse_one(sql, dialect="clickhouse" if engine == "clickhouse" else "postgres")
        return True
    except Exception:
        return False


def first_error(text: str) -> str:
    m = re.search(r"DB::Exception: (.*?)(?: \(version|$)", text or "", re.S)
    return " ".join(((m.group(1) if m else text) or "").split())[:200]


class PlanGate:
    """One sandbox of one engine with the schema built, answering plan() per statement."""

    def __init__(self, engine: str, sandbox):
        self.engine = engine
        self.sb = sandbox
        self.created = 0
        self.failed: list[str] = []

    # ---- schema --------------------------------------------------------------------------------------
    def build_postgres(self, catalog: dict | None, inventory: dict | None) -> None:
        def q(n: str) -> str:
            return '"' + n.replace('"', '""') + '"'
        for ext in ("pg_trgm", '"uuid-ossp"', "pgcrypto"):
            self.sb._try(f"CREATE EXTENSION IF NOT EXISTS {ext}")
        tabs = []
        for t in (catalog or {}).get("tables") or []:
            tabs.append((t.get("schema") or "public", t["name"], [(c["name"], c.get("type") or "text") for c in t.get("columns") or []]))
        for t in (inventory or {}).get("tables") or []:
            if t.get("test_only") or t.get("engine") not in ("", None, "postgres") or "«" in t.get("name", ""):
                continue
            n = t["name"].replace('"', "")
            sch, nm = n.split(".", 1) if "." in n else ("public", n)
            if t.get("columns"):
                tabs.append((sch, nm, [(c["name"], c.get("type") or "text") for c in t["columns"]]))
        done = set()
        for sch, nm, cols in tabs:
            if (sch, nm) in done or not cols:
                continue
            self.sb._try(f"CREATE SCHEMA IF NOT EXISTS {q(sch)}")
            err = self.sb._try(f"CREATE TABLE {q(sch)}.{q(nm)} ({', '.join(f'{q(c)} {ty}' for c, ty in cols)})")
            if err:
                err = self.sb._try(f"CREATE TABLE {q(sch)}.{q(nm)} ({', '.join(f'{q(c)} text' for c, _ in cols)})")
            if err:
                self.failed.append(f"{sch}.{nm}")
            else:
                done.add((sch, nm))
                self.created += 1

    def build_clickhouse(self, catalog: dict | None) -> None:
        from ..engines.clickhouse import plain_engine
        tabs = sorted((catalog or {}).get("tables") or [], key=lambda t: t.get("engine") in ("View", "MaterializedView"))
        for d in {t["database"] for t in tabs}:
            self._ch(f"CREATE DATABASE IF NOT EXISTS `{d}`")
        seen: set[str] = set()
        pending = tabs
        for _round in range(3):
            failed = []
            for t in pending:
                sql = plain_engine(t.get("create_sql") or "")
                if "storage_policy" in sql:
                    sql = re.sub(r"SETTINGS .*$", "", sql)
                cols = ", ".join(f"`{c['name']}` {c['type']}" for c in t.get("columns") or [])
                if t.get("engine") == "MaterializedView" or (_round == 2 and cols):
                    sql = f"CREATE TABLE `{t['database']}`.`{t['name']}` ({cols}) ENGINE=MergeTree ORDER BY tuple()" if cols else ""
                if not sql or self._ch(sql) is not None:
                    failed.append(t)
                    continue
                self.created += 1
                if t["name"] not in seen and t["database"] != "default":
                    seen.add(t["name"])
                    # unqualified names resolve in `default`: a copy of each name's first definition is put there
                    if t.get("engine") == "View":
                        self._ch(re.sub(r"CREATE VIEW \S+", f"CREATE VIEW default.`{t['name']}`", sql, count=1))
                    else:
                        self._ch(f"CREATE TABLE IF NOT EXISTS default.`{t['name']}` AS `{t['database']}`.`{t['name']}`")
            pending = failed
            if not pending:
                break
        self.failed += [f"{t['database']}.{t['name']}" for t in pending]

    def _ch(self, sql: str) -> str | None:
        try:
            self.sb._http(sql)
            return None
        except Exception as e:        # QueryError: the server's message
            return str(e)

    # ---- one statement -------------------------------------------------------------------------------
    def plan(self, sql: str) -> dict:
        k = kind(sql)
        out = {"kind": k, "parsed": parses(sql, self.engine), "planned": None, "error": ""}
        if k not in ("select", "insert", "update", "delete"):
            return out
        if self.engine == "clickhouse":
            return {**out, **self._plan_ch(sql, k)}
        s = pg_binds(sql).strip().rstrip(";")
        # one statement per call: an error is then always this statement's (PREPARE plans, it never executes)
        err = self.sb._try(f"PREPARE codecop_family_plan AS {s}")
        if not err:
            self.sb._try("DEALLOCATE codecop_family_plan")
        return {**out, "planned": not err, "error": " ".join(err.split())[:200]}

    def _plan_ch(self, sql: str, k: str) -> dict:
        best = None
        for stand in CH_STANDINS:
            s = re.sub(r"\s+FORMAT\s+\w+\s*$", "", ch_binds(sql, stand).strip().rstrip(";"), flags=re.I)
            if k == "select":
                err = self._ch("EXPLAIN PLAN " + s)
            elif k == "insert":
                m = re.search(r"\b(SELECT|WITH)\b.*", s, re.S | re.I)
                t = re.match(r"\s*INSERT\s+INTO\s+(?:TABLE\s+)?([`\w.]+)", s, re.I)
                err = None if t else "no target"
                if t:
                    try:
                        if self.sb._http("EXISTS TABLE " + t.group(1)).strip() == "0":
                            err = "UNKNOWN_TABLE " + t.group(1)
                    except Exception as e:
                        err = str(e)
                if err is None and m and not re.search(r"\bVALUES\b", s[:m.start()], re.I):
                    err = self._ch("EXPLAIN PLAN " + m.group(0))
            else:
                return {"planned": None, "error": ""}
            r = {"planned": err is None, "error": first_error(err or "")}
            if best is None or r["planned"]:
                best = r
            if r["planned"] or not CH_RETRY.search(err or ""):
                break
        return best


def run(out_dir: Path, families_doc: dict, *, catalogs: dict[str, dict], inventory: dict | None, versions: dict[str, str],
        log=lambda m: None) -> dict:
    """Plan every variant of every family, one sandbox per engine; write families_plan.json and return it."""
    from ..engines.clickhouse import ClickHouseSandbox
    from ..engines.postgres import PostgresSandbox
    try:
        before = json.loads((Path(out_dir) / "families_plan.json").read_text())
    except (OSError, ValueError):
        before = {}
    result: dict[str, dict] = dict(before.get("variants") or {})     # a variant planned once is not planned again
    report: dict[str, dict] = dict(before.get("engines") or {})
    by_engine: dict[str, dict[str, str]] = {}
    for f in families_doc.get("families") or []:
        eng = f["site"].get("engine") or "postgres"
        for v in f["variants"]:
            if v["id"] not in result:
                by_engine.setdefault(eng, {})[v["id"]] = v["sql"]
    for eng, stmts in by_engine.items():
        if eng not in ("postgres", "clickhouse"):
            continue
        sb = PostgresSandbox(versions.get("postgres", "16")) if eng == "postgres" else ClickHouseSandbox(versions.get("clickhouse", "25.8"))
        sb.start()
        try:
            gate = PlanGate(eng, sb)
            if eng == "postgres":
                gate.build_postgres(catalogs.get("postgres"), inventory)
            else:
                gate.build_clickhouse(catalogs.get("clickhouse"))
            log(f"{eng}: {gate.created} tables created, {len(gate.failed)} not")
            for vid, sql in stmts.items():
                result[vid] = gate.plan(sql)
            report[eng] = {"tables": gate.created, "tables_failed": gate.failed[:50], "variants": len(stmts),
                           "planned": sum(1 for v in stmts if result[v].get("planned"))}
        finally:
            sb.stop()
    doc = {"schema_version": 1, "engines": report, "variants": result}
    (Path(out_dir) / "families_plan.json").write_text(json.dumps(doc))
    return doc
