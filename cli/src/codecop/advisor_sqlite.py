"""SQLite: index experiments for full scans and expensive repeated lookups.

Not a port of the PostgreSQL advisor (advisor.py): bounded candidates per statement, proved on the SQLite sandbox file with
the PostgreSQL advisor's bench (advisor_bench.run_table), worth (advisor_worth.py) and growth (advisor_growth.py), so a
suggestion leaves in the shared `table_suggestion` shape like any other.

  1. Candidates (`advise`, no database). A SELECT of the run on one table whose WHERE is equalities joined by AND
     (a parameter or a literal) and, when a LIMIT follows, an ORDER BY on its columns. Key: the equality columns, then
     the ORDER BY columns. One suggestion per distinct key per table (`max_indexes_per_table`, most statements first).
  2. Gate (`gate`, on the loaded file, before the index is built). The key's first column must lead no index the table
     has (its primary key included), and one statement it serves must read, as a full scan, at least `full_scan_share`
     of the table's rows (SQLITE_STMTSTATUS_FULLSCAN_STEP). Joins and correlated extrema can instead qualify
     through repeated page accesses per result. For correlated extrema the whole key must be missing.
  3. Proof: advisor_bench.run_table. Pages decide, the same rows by the result hash, the no-match run where a lookup can
     stop early (nomatch.py), the table's other statements checked for regressions.
  4. Insert side (`write_cost`): the same rows inserted into two copies of the empty table in a scratch file, one with
     the index, in `insert_blocks` commits alternating sides, `insert_rounds` times: time (each block's fastest round),
     VM steps, pages written to the file (SQLITE_DBSTATUS_CACHE_WRITE, as `written_bytes_ratio`) and pages on disk.
     synchronous=OFF, so the time is the B-tree work and not the disk's sync. writecost's limits and
     blockers.insert_cost_rule decide. A statement whose EXPLAIN QUERY PLAN the index leaves unchanged keeps its
     baseline (`plan_shape`): sub-millisecond timer noise is not a slower statement.
  5. Growth (`grow`/`shrink`, called by advisor_growth.run): the table's rows copied in place, one column of each unique
     key made distinct; the copies deleted by rowid afterwards.
  6. Size (`judge`, after advisor_worth): a suggestion Fixed on a table whose rows nobody measured (no real catalog) is
     a "Possible fix" (not_judged / needs_production_fact, precision.is_possible) with its numbers and the size question.

No ANALYZE: applications rarely run it, and the sandbox plans as they do. A plain index only; a unique one is the
application's decision.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import sqlite3
import time
import uuid

from . import advisor as A
from .engines.base import QueryError

ENGINE = "sqlite"
FULL_SCAN_SHARE = 0.8       # [advisor] sqlite_full_scan_share: a full scan reads at least this share of the table's rows


def _ident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _index_name(table: str, cols: list[tuple[str, bool]]) -> str:
    base = re.sub(r"_+", "_", "codecop_" + A.short(table) + "_" + "_".join(re.sub(r"\W+", "_", c) for c, _ in cols)).lower()
    if len(base) > 55:
        base = base[:46] + "_" + hashlib.sha1(repr(cols).encode()).hexdigest()[:8]
    return base + "_idx"


def _key_of(tree, t, cfg):
    """Equality lookup and optional ordering on a single table."""
    reads = A.reads_of(tree, {t: set()}, cfg)
    if len(reads) != 1:
        return None
    r = reads[0]
    if r.runtime_where or r.joins or r.wrapped or any(k.startswith("expr:") for k in r.eq):
        return None
    if not r.eq and (r.in_ or r.range):
        return None             # a range or IN with no equality: not this rule's
    cols = [(k, False) for k in r.eq] + [(s["column"], bool(s.get("desc"))) for s in r.sort if s["column"] not in r.eq]
    if not cols:
        return None
    return cols[:int(cfg["max_key_columns"])]


def _lookup_keys(c, cfg):
    """Offer bounded access paths. Only the sandbox can establish their benefit."""
    tables = {A.short(t): set() for t in c.get("tables") or []}
    if not 1 <= len(tables) <= 2 or int(cfg["max_key_columns"]) < 1:
        return
    text, runtime = A.prepare_sql(c["baseline_sql"])
    try:
        tree = A.sqlglot.parse_one(text, read="sqlite")
    except Exception:
        return
    E = A.exp
    if runtime or not isinstance(tree, E.Select):
        return
    selects = list(tree.find_all(E.Select))
    if len(tables) == 1 and len(selects) == 1:
        table = next(iter(tables))
        if cols := _key_of(tree, table, cfg):
            yield table, cols, "full_scan_lookup"
        return
    if any(v.get("kind") == "index" and v.get("setup_sql") for v in c.get("variants") or []):
        return  # already has a separate index experiment
    if len(tables) == 2 and len(selects) == 1 and cfg["join_keys"] and len(tree.args.get("joins") or []) == 1:
        # Even two indexed probes can visit every row belonging to a busy
        # parent. Try filtering on the opposite side before starting the join.
        for r in A.reads_of(tree, tables, cfg):
            if r.partners and len(r.eq) == 1 and not (r.wrapped or r.runtime_where):
                key = next(iter(r.eq))
                if not key.startswith("expr:"):
                    yield r.table, [(key, False)], "join_lookup"
        return
    if len(tables) != 1 or len(selects) != 2 or int(cfg["max_key_columns"]) < 2:
        return
    # SELECT MIN/MAX(value) FROM t inner WHERE inner.key = outer.key.
    # A single-column key still visits every row in the group per invocation.
    inner = selects[1]
    if not isinstance(inner.parent, E.Subquery) or len(inner.expressions) != 1 or inner.args.get("group"):
        return
    sources = [s.args.get("from_") or s.args.get("from") for s in selects]
    if any(not f or not isinstance(f.this, E.Table) for f in sources) or tree.find(E.Join, E.CTE):
        return
    if any(A.short(f.this.name) not in tables for f in sources):
        return
    left, right = (f.this.alias_or_name.lower() for f in sources)
    agg = inner.expressions[0]
    where = inner.args.get("where")
    if left == right or not isinstance(agg, (E.Min, E.Max)) or not isinstance(agg.this, E.Column):
        return
    if agg.this.table.lower() not in ("", right) or not where or not isinstance(where.this, E.EQ):
        return
    a, b = where.this.this, where.this.expression
    if not isinstance(a, E.Column) or not isinstance(b, E.Column):
        return
    if a.table.lower() == left:
        a, b = b, a
    if a.table.lower() == right and b.table.lower() == left and a.name.lower() != agg.this.name.lower():
        yield next(iter(tables)), [(a.name, False), (agg.this.name, False)], "correlated_extreme"


def advise(rank: dict | None, settings: dict | None = None, inventory: dict | None = None) -> dict | None:
    """The document of advisor.json's `sqlite` entry over the run's SQLite statements; None when there are none."""
    if not rank or rank.get("engine") != ENGINE:
        return None
    cfg = A.settings_of(settings)
    declared = {(A.short(t.get("name")), str(col.get("name") or "").lower()): str(col.get("type") or "").lower()
                for t in (inventory or {}).get("tables") or [] for col in t.get("columns") or [] if isinstance(col, dict)}
    keys: dict[str, dict[tuple, list[dict]]] = {}
    statements, refs = [], {}
    priority = ("full_scan_lookup", "join_lookup", "correlated_extreme")
    for c in rank.get("candidates") or []:
        if not c.get("baseline_sql") or not c.get("id") or c.get("sql_from") == "query_log" or isinstance(c.get("write"), dict):
            continue
        ref = f"site:{c['id']}"
        site = c.get("site") or {}
        statements.append({"ref": ref, "site_ids": [c["id"]], "tables": [A.short(t) for t in c.get("tables") or []],
                           "finding": c.get("finding"), "file": site.get("file"), "line": site.get("line"), "sql_from": c.get("sql_from")})
        for t in c.get("tables") or []:
            refs.setdefault(A.short(t), []).append(ref)
        for table, columns, source in _lookup_keys(c, cfg):
            if cfg["skip_boolean_keys"] and all(declared.get((table, k.lower()), "").startswith("bool") for k, _ in columns):
                continue
            columns = [(name.lower(), desc) for name, desc in columns]
            keys.setdefault(table, {}).setdefault(tuple(columns), []).append({**statements[-1], "lookup": source})
    suggestions = []
    for t in sorted(keys):
        ranked = sorted(keys[t].items(), key=lambda kv: (-len(kv[1]), kv[0]))[: int(cfg["max_indexes_per_table"])]
        for cols, served in ranked:
            cols = list(cols)
            name = _index_name(t, cols)
            ddl = f"CREATE INDEX {_ident(name)} ON {_ident(t)} ({', '.join(_ident(c) + (' DESC' if d else '') for c, d in cols)})"
            suggestions.append({
                "id": f"IX-{len(suggestions) + 1:03d}", "fingerprint": hashlib.sha1(f"{ENGINE}|index|{t}|{ddl}".encode()).hexdigest()[:12],
                "engine": ENGINE, "kind": "index", "table": t, "name": name, "ddl": [ddl],
                "source": max((x["lookup"] for x in served), key=priority.index),
                "key": {"columns": [{"column": c, "expression": False, "desc": d} for c, d in cols], "include": [], "where": "", "method": "btree"},
                "serves": [{"statement": x["ref"], "lookup": x["lookup"], "finding": x["finding"], "site_ids": x["site_ids"], "sql_from": x["sql_from"],
                            "file": x["file"], "line": x["line"], "weight": 1.0, "share": round(1 / len(refs.get(t) or [1]), 4),
                            "basis": "static"} for x in served],
                "basis": {"weights": "static"}})
    if not statements:
        return None
    doc = {"schema_version": A.SCHEMA_VERSION, "engine": ENGINE, "settings": cfg,
           "basis": {"weights": "static", "statements_read": len(statements)},
           "tables": [{"table": t, "statement_refs": refs[t], "existing_indexes": []} for t in sorted(refs) if t in keys],
           "statements": statements, "table_suggestions": suggestions, "handoffs": [], "hygiene": []}
    doc["summary"] = A.summarize(doc)
    return doc


# ---- on the loaded sandbox file ------------------------------------------------------------------------------------

def _leading(sb, table: str, columns: list[str]) -> bool:
    """A usable key prefix on the sandbox table, including primary keys."""
    q = sb._q(table)
    out = {str(c["name"]).lower() for c in sb.rows(f"PRAGMA table_info({q})") if int(c.get("pk") or 0) == 1}
    if len(columns) == 1 and columns[0] in out:
        return True
    for ix in sb.rows(f"PRAGMA index_list({q})"):
        info = sb.rows(f"PRAGMA index_info({_ident(ix['name'])})")
        prefix = [str(c["name"] or "").lower() for c in sorted(info, key=lambda c: c["seqno"])]
        if prefix[:len(columns)] == columns:
            return True
    return False


def gate(settings: dict | None):
    """The check run_table makes before building a suggestion: '' to build it, else why it is no suggestion."""
    share = float((settings or {}).get("sqlite_full_scan_share") or FULL_SCAN_SHARE)
    booleans = A.settings_of(settings)["skip_boolean_keys"]
    rows: dict[str, int] = {}

    def check(sb, table: str, s: dict, served: dict) -> str:
        cols = [str(c.get("column") or "").lower() for c in (s.get("key") or {}).get("columns") or []]
        try:
            if _leading(sb, table, cols if s.get("source") == "correlated_extreme" else cols[:1]):
                return "already_indexed"
            types = {str(c["name"]).lower(): str(c.get("type") or "").upper() for c in sb.rows(f"PRAGMA table_info({sb._q(table)})")}
            # a flag: declared boolean, or (an ORM's boolean mode stores 0/1 in an INTEGER) two values at most
            if booleans and all(types.get(c, "").startswith("BOOL") or
                                int(sb.rows(f"SELECT count(DISTINCT {_ident(c)}) AS n FROM {sb._q(table)}")[0]["n"] or 0) <= 2 for c in cols):
                return "boolean_key"
            if table not in rows:
                rows[table] = int(sb.table_stats(table).get("rows") or 0)
        except QueryError:
            return "sandbox_could_not_run"
        n = rows[table]
        lookups = {x["statement"]: x.get("lookup") for x in s.get("serves") or []}
        for ref, m in served.items():
            if not m.ok:
                continue
            if (lookups.get(ref) or s.get("source")) == "full_scan_lookup":
                if n and m.read_rows >= share * n:
                    return ""
            elif m.result_rows > 0 and m.pages >= max(16, 8 * m.result_rows):
                # A join or correlated lookup may visit many pages without
                # a full scan. Require substantial work per populated result.
                return ""
        return "not_a_full_scan"
    return check


def plan_shape(sb, form: dict | None) -> str | None:
    """EXPLAIN QUERY PLAN of a runnable form, as text (advisor_bench.plan_shapes): an unchanged plan reads the same pages,
    so its baseline stands for the run with the index and timer noise is not taken for a slower statement."""
    if not form:
        return None
    try:
        rows = sb.rows("EXPLAIN QUERY PLAN " + form["sql"].strip().rstrip(";"), form.get("params"))
    except QueryError:
        return None
    return "\n".join(str(r.get("detail")) for r in rows)


DROPPED = ("already_indexed", "not_a_full_scan", "boolean_key")


def index_bytes(sb, name: str) -> int | None:
    try:
        got = sb.rows(f"SELECT coalesce(sum(pgsize), 0) AS b FROM dbstat WHERE name = '{name.replace(chr(39), chr(39) * 2)}'")
        return int(got[0]["b"]) if got else None
    except QueryError:
        return None


def _columns(con, table: str) -> list[str]:
    return [r[1] for r in con.execute(f"PRAGMA table_xinfo({_ident(table)})") if r[6] == 0]


def write_cost(sb, table: str, ddl: list[str], settings: dict | None) -> dict:
    """The insert side of one index: {measured, rows, insert_time_ratio(s|_range), written_bytes_ratio, storage_ratio, ...}."""
    from .engines.sqlite import FUNCTIONS
    from .loopcommit import DB_CACHE_WRITE, _open
    from .writecost import _median, near_limit, settings_of, within
    cfg = settings_of(settings)
    if not cfg["insert_cost"]:
        return {"measured": False, "reason": "insert_cost_off"}
    name = sb._name(table)
    tag = uuid.uuid4().hex[:8]
    template = os.path.join(sb.dir, f"codecop_wc_{tag}.db")
    paths = {"base": os.path.join(sb.dir, f"codecop_wc_{tag}_base.db"), "var": os.path.join(sb.dir, f"codecop_wc_{tag}_var.db")}
    try:
        objects = sb.rows(f"SELECT type, sql FROM sqlite_master WHERE tbl_name = '{name.replace(chr(39), chr(39) * 2)}' "
                          "AND sql IS NOT NULL AND type IN ('table', 'index') ORDER BY type = 'index'")
        n = min(int(sb.table_stats(name).get("rows") or 0), int(cfg["insert_rows"]))
        if n <= 0 or not objects:
            return {"measured": False, "reason": "table_empty"}
        con = sqlite3.connect(template, isolation_level=None)
        try:
            for f, (k, fn) in FUNCTIONS.items():
                con.create_function(f, k, fn, deterministic=True)
            for o in objects:
                con.execute(o["sql"])
            cols = ", ".join(_ident(c) for c in _columns(con, name))
        finally:
            con.close()
        blocks = max(min(int(cfg["insert_blocks"]), n), 1)
        per = -(-n // blocks)
        rounds = max(int(cfg.get("insert_rounds") or 1), 1)
        ratios, totals = [], {"base": [0.0, 0], "var": [0.0, 0]}
        best = {"base": [float("inf")] * blocks, "var": [float("inf")] * blocks}     # each block's fastest round
        steps = {"base": 0, "var": 0}
        for r in range(rounds):
            for side, path in paths.items():
                shutil.copyfile(template, path)
                if side == "var":
                    con = sqlite3.connect(path, isolation_level=None)
                    try:
                        for stmt in ddl:
                            con.execute(stmt)
                    finally:
                        con.close()
            meters = {side: _open(path) for side, path in paths.items()}
            took = {"base": 0.0, "var": 0.0}
            try:
                for m in meters.values():
                    m.run("PRAGMA synchronous = OFF", sb.statement_timeout_s)
                    m.run(f"ATTACH DATABASE '{sb.path.replace(chr(39), chr(39) * 2)}' AS src", sb.statement_timeout_s)
                    m._db_status(DB_CACHE_WRITE)            # reset
                for k in range(blocks):
                    order = ("base", "var") if (k + r) % 2 == 0 else ("var", "base")
                    for side in order:
                        started = time.perf_counter()
                        got = meters[side].run(f"INSERT INTO main.{_ident(name)} ({cols}) SELECT {cols} FROM src.{_ident(name)} "
                                               f"LIMIT {per} OFFSET {k * per}", sb.statement_timeout_s)
                        ms = (time.perf_counter() - started) * 1000
                        took[side] += ms
                        best[side][k] = min(best[side][k], ms)
                        if r == 0:
                            steps[side] += got.vm_steps
                for side, m in meters.items():
                    totals[side][0] += took[side]
                    totals[side][1] += m._db_status(DB_CACHE_WRITE)
            finally:
                for m in meters.values():
                    m.close()
            if took["base"] > 0:
                ratios.append(round(took["var"] / took["base"], 3))
        pages = {}
        for side, path in paths.items():
            con = sqlite3.connect(path)
            try:
                pages[side] = int(con.execute("PRAGMA page_count").fetchone()[0]) - int(con.execute("PRAGMA freelist_count").fetchone()[0])
            finally:
                con.close()
        out = {"measured": True, "rows": n, "blocks": blocks, "rounds": rounds,
               "basis": "the same rows inserted into an empty copy of the table with and without the index (synchronous off)",
               # each block's fastest of the rounds: what an insert costs with nothing beside it (the machine's load
               # moved single rounds by more than the index did)
               "insert_time_ratio": round(sum(best["var"]) / sum(best["base"]), 3) if sum(best["base"]) else None,
               "insert_time_ratios": ratios, "insert_time_ratio_median_of_rounds": _median(ratios) if ratios else None,
               "insert_vm_steps_ratio": round(steps["var"] / steps["base"], 3) if steps["base"] else None,
               "written_bytes_ratio": round(totals["var"][1] / totals["base"][1], 3) if totals["base"][1] else None,
               "pages_written": [totals["base"][1], totals["var"][1]],
               "storage_ratio": round(pages["var"] / pages["base"], 3) if pages.get("base") else None,
               "thresholds": {"insert_cost_max_time_ratio": cfg["insert_cost_max_time_ratio"],
                              "insert_cost_max_storage_ratio": cfg["insert_cost_max_storage_ratio"]}}
        out["within"] = within(out, cfg)
        out["near_limit"] = near_limit(out, cfg)
        return out
    except (QueryError, sqlite3.Error, OSError, RuntimeError) as e:
        return {"measured": False, "reason": "server_error", "error": str(e)[:300]}
    finally:
        for p in [template, *paths.values()]:
            for ext in ("", "-journal", "-wal", "-shm"):
                try:
                    os.remove(p + ext)
                except OSError:
                    pass


def _distinct(col: str, q: str) -> str:
    """A copy's value of a unique column, distinct from every row's: a number moved by k times the column's range, text
    suffixed. By the value stored, not the declared type: a type SQLite does not know (an ORM's field name) has NUMERIC
    affinity and may hold text."""
    c = _ident(col)
    num = f"typeof({c}) IN ('integer', 'real')"
    return f"CASE WHEN {num} THEN {c} + k * (SELECT max({c}) - min({c}) + 1 FROM {q} WHERE {num}) ELSE {c} || '~g' || k END"


def grow(sb, table: str, factor: int, max_rows: int) -> dict:
    """The table grown in place (advisor_growth.grow's contract): {grown: True, rows, factor, max_rowid} or {grown: False, why}."""
    q = sb._q(table)
    name = sb._name(table)
    try:
        n = int(sb.rows(f"SELECT count(*) AS n FROM {q}")[0]["n"] or 0)
        if n <= 0:
            return {"grown": False, "why": "empty_table"}
        copies = min(int(factor), max(int(max_rows) // n, 1)) - 1
        if copies < 1:
            return {"grown": False, "why": "at_growth_max_rows"}
        if sb.rows(f"SELECT 1 AS x FROM sqlite_master WHERE name = '{name.replace(chr(39), chr(39) * 2)}' AND sql LIKE '%WITHOUT%ROWID%'"):
            return {"grown": False, "why": "without_rowid"}
        cols = [c for c in sb.rows(f"PRAGMA table_xinfo({q})") if int(c.get("hidden") or 0) == 0]
        types = {c["name"]: str(c.get("type") or "") for c in cols}
        uniques = [[c["name"] for c in cols if int(c.get("pk") or 0) > 0]]
        for ix in sb.rows(f"PRAGMA index_list({q})"):
            if int(ix.get("unique") or 0):
                uniques.append([i["name"] for i in sb.rows(f"PRAGMA index_info({_ident(ix['name'])})") if i.get("name")])
        distinct: dict[str, str] = {}
        for u in uniques:
            if u and not any(c in distinct for c in u) and u[0] in types:
                distinct[u[0]] = _distinct(u[0], q)
        names = ", ".join(_ident(c["name"]) for c in cols)
        exprs = ", ".join(distinct.get(c["name"]) or _ident(c["name"]) for c in cols)
        top = int(sb.rows(f"SELECT coalesce(max(rowid), 0) AS m FROM {q}")[0]["m"] or 0)
        sb.execute(f"WITH RECURSIVE codecop_g(k) AS (SELECT 1 UNION ALL SELECT k + 1 FROM codecop_g WHERE k < {copies}) "
                   f"INSERT INTO {q} ({names}) SELECT {exprs} FROM {q}, codecop_g")
        after = int(sb.rows(f"SELECT count(*) AS n FROM {q}")[0]["n"] or 0)
    except QueryError as e:
        return {"grown": False, "why": "copy_failed", "error": str(e).splitlines()[0][:200]}
    return {"grown": True, "rows": [n, after], "factor": copies + 1, "max_rowid": top}


def shrink(sb, table: str, state: dict) -> None:
    if not state.get("grown"):
        return
    try:
        sb.execute(f"DELETE FROM {sb._q(table)} WHERE rowid > {int(state['max_rowid'])}")
    except QueryError:
        pass


# ---- the verdicts --------------------------------------------------------------------------------------------------

def apply_record(doc: dict, record: dict | None, insert_settings: dict | None = None, worth_inputs: dict | None = None) -> dict:
    """advisor_bench.apply_record for this advisor: a suggestion the gate dropped is removed, the rest judged as the
    PostgreSQL advisor's are, then a Fixed one on a table of no measured size becomes a possible fix (`judge`)."""
    from . import advisor_bench
    dropped = set()
    for sc in (record or {}).get("scales") or []:
        dropped |= {r.get("fingerprint") for r in sc.get("results") or [] if r.get("skip") in DROPPED}
    if dropped:
        doc["table_suggestions"] = [s for s in doc.get("table_suggestions") or [] if s.get("fingerprint") not in dropped]
        doc["dropped"] = sorted(x for x in dropped if x)
    advisor_bench.apply_record(doc, record, insert_settings, worth_inputs)
    judge(doc, worth_inputs)
    return doc


def judge(doc: dict, worth_inputs: dict | None) -> None:
    """Fixed on a table whose rows nobody measured: not_judged / needs_production_fact, a "Possible fix"."""
    plausible = (worth_inputs or {}).get("plausible") or {}
    measured = (worth_inputs or {}).get("measured_rows") or {}
    for s in doc.get("table_suggestions") or []:
        v = s.get("verdict") or {}
        t = A.short(s.get("table"))
        if v.get("state") != "fixed" or (plausible.get(t) or (0, ""))[1] == "real catalog":
            continue
        ev = dict(v.get("evidence") or {})
        rg = s.get("read_gain") or {}
        grows = ev.get("grows") if isinstance(ev.get("grows"), dict) else {}
        head = grows.get("words") if grows.get("fix") else \
            (f"reads {rg.get('pages_before')} -> {rg.get('pages_after')} pages, same rows" + (f", at {measured[t]:,} rows" if measured.get(t) else ""))
        ev.update(verified=True, assumed=True, was="verified",
                  possible={"words": f"{head}; how many rows the table holds in production is not known"})
        s["verdict"] = {"state": "not_judged", "reason": "needs_production_fact", "from": "sandbox", "evidence": ev}
    doc["summary"] = A.summarize(doc)
