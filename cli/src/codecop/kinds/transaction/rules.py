"""Rules (free: no agent, no sandbox): transaction shapes and the query call sites discovery found, classified into the
canonical scenarios, each with its mechanical fix where one exists.

- queue_claim: a claim `SELECT .. ORDER BY .. LIMIT .. FOR UPDATE` without SKIP LOCKED on a queue-like filter;
- poll_then_mark: a poll for unmarked rows (an anti-join on a marker table, `marker IS NULL`, `status = 'pending'`)
  without a lock, and a mark of the same rows (INSERT into the marker table, UPDATE of the marker) in the same file;
- read_modify_write: a keyed read of a column and an UPDATE writing that column from a value in the same function, no
  lock; or an ORM object read, changed from its own value and saved;
- call_in_transaction: an HTTP/RPC/LLM call, sleep, publish or subprocess inside a transaction after a row was locked
  (UPDATE, DELETE, SELECT .. FOR UPDATE; on SQLite any write);
- lock_order: two transactions that write the same two tables in opposite orders, or one that updates two rows of a table
  by two different keys in the order the caller gives;
- fk_without_index: a foreign key whose child has no index starting with its columns, and code that deletes (or
  updates the key of) the parent; from the pulled catalog when there is one, else the repository's DDL;
- sqlite_deferred_begin: a SQLite transaction (deferred BEGIN) that reads before it writes;
- sqlite_no_wal_timeout: a SQLite database opened without WAL or without a busy timeout, in a repository that writes it;
- check_then_insert (check_insert.py): a keyed read, then an insert of that key when none was found, nothing unique;
- next_number, next_number_cliff (next_number.py): the last number read, plus one, written; and where that breaks by size;
- act_without_claim (claim.py): one row read by key, its status tested, acted on, the status set only after;
- check_then_debit (checked_debit.py): a value read, checked in the application, then debited by a write with no guard.

Each candidate keeps the facts the planner binds (statements in order, tables) and the reason it was chosen; what the
rules cannot classify is marked `ask`.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from pathlib import Path

from ... import oneoff
from .. import site_id
from . import shapes

QUEUEISH = re.compile(r"(?:status|state|queued?|pending|scheduled|next_run|run_at|available|attempts|claimed|locked|lease|visible|due|job|task|outbox)", re.I)
UNMARKED = re.compile(r"LEFT\s+(?:OUTER\s+)?JOIN\s+([\w.\"]+)\s+(?:AS\s+)?(\w+)\s+ON\b.*?\bWHERE\b.*?\b\2\.(\w+)\s+IS\s+NULL|"
                      r"NOT\s+EXISTS\s*\(\s*SELECT\b.*?\bFROM\s+([\w.\"]+)|"
                      r"\b(\w*(?:processed|delivered|sent|handled|notified|published|claimed|picked|acked|consumed|dispatched|posted|synced|"
                      r"enqueued|emitted|exported|reported)\w*)\s+IS\s+NULL|"
                      r"\b(status|state)\s*(?:=|IN)\s*\(?\s*'(pending|queued|new|ready|waiting|scheduled|unsent|created|open|todo)'", re.I | re.S)
ONE_OFF = re.compile(r"/(?:migrations?|modelmigration|alembic|versions|scripts?|examples?|internal_docs|docs?|fixtures|seeds?|benchmarks?|perf)/", re.I)
# a column the code most likely changes by arithmetic on its own value: the rules measure it without asking
COUNTER = re.compile(r"(?:count|total|balance|qty|quantity|hits|views|amount|seq|version|^n_|num_|attempts|used|remaining|credits|tokens|spent|"
                     r"score|stock|points|sum|size|bytes|retries)", re.I)
LOCK_FOR = re.compile(r"\bFOR\s+(?:NO\s+KEY\s+)?UPDATE\b", re.I)
KEY_LOOKUP = re.compile(r"\b\w*id\s*=\s*(?:\$\d+|\?|%s|:\w+|@\w+)", re.I)
QUEUE_FILTER = re.compile(r"\b\w*(?:status|state|queued|pending|scheduled|run_at|next_run\w*|available_at|visible_at|locked_at|claimed_at|"
                          r"lease\w*|locked_until|claimed_until|attempts)\b\s*(?:=\s*'|IN\s*\(\s*'|IS\s+(?:NOT\s+)?NULL|<=?\s*(?:now|current_timestamp))", re.I)
SKIPPED = re.compile(r"\bSKIP\s+LOCKED\b|\bNOWAIT\b", re.I)
ORDER_LIMIT = re.compile(r"\bORDER\s+BY\b.*\bLIMIT\b|\bLIMIT\b", re.I | re.S)
KEYED = re.compile(r"\bWHERE\b[^;]*?\b(\w+)\s*=\s*(\$\d+|\?|%s|:\w+|@\w+|%\(\w+\)s)", re.I | re.S)
SET_PARAM = re.compile(r"\bSET\b(.*?)\bWHERE\b", re.I | re.S)
# read-modify-write: a placeholder, or the «expression» an ORM reader wrote for a value of the code; a column may be quoted
RMW_PARAM = r"(?:\$\d+|\?|%s|:\w+|@\w+|%\(\w+\)s|«[^»]*»)"
RMW_KEYED = re.compile(rf"\bWHERE\b[^;]*?\b(\w+)\"?\s*=\s*{RMW_PARAM}", re.I | re.S)
RMW_SET = re.compile(rf"\b(\w+)\"?\s*=\s*({RMW_PARAM})")
# a lock the function takes before the statement: in SQL, or through a helper named for it
LOCK_TAKEN = re.compile(r"\bFOR\s+(?:NO\s+KEY\s+)?UPDATE\b|\bpg_(?:try_)?advisory(?:_xact)?_lock\b|\bLOCK\s+TABLE\b|\bGET_LOCK\s*\(|"
                        r"\w*for_update\s*\(|advisory_?lock|acquire_?lock|withLock|(?<![\w])with_lock\b|\block!", re.I)
BOUND = [re.compile(p) for p in (r"\{\s*data\s*:\s*([A-Za-z_$][\w$]*)",                       # const { data: row } = await supabase...
                                 r"(?:const|let|var)\s+\[\s*([A-Za-z_$][\w$]*)",               # const [row] = await db.select()...
                                 r"(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=(?!=)",
                                 r"^\s*([A-Za-z_]\w*)\s*(?:,\s*\w+\s*)?(?::[^=]+)?:?=(?!=)")]   # row = ...; row, err := ...


def bare(t: str) -> str:
    return str(t or "").replace('"', "").split(".")[-1].lower()


def lock_of(sql: str) -> str:
    s = sql or ""
    if SKIPPED.search(s):
        return "skip_locked" if re.search(r"SKIP\s+LOCKED", s, re.I) else "nowait"
    if LOCK_FOR.search(s):
        return "for_update"
    if re.search(r"\bFOR\s+(?:KEY\s+)?SHARE\b", s, re.I):
        return "for_share"
    return ""


def step_of(q: dict) -> dict:
    op = (q.get("statement") or "other").lower()
    table = (q.get("writes") or q.get("tables") or [""])[0]
    return {"line": q.get("line"), "op": op if op in ("select", "insert", "update", "delete") else "other", "table": bare(table),
            "lock": lock_of(q.get("sql") or ""), "site": q.get("id"), "sql": " ".join(str(q.get("sql") or "").split())[:4000],
            "engine": q.get("engine") or ""}


def is_write(st: dict) -> bool:
    return st["op"] in ("insert", "update", "delete")


class Index:
    """The query call sites by file and by function name."""

    def __init__(self, inventory: dict):
        self.sites = [s for s in (inventory or {}).get("call_sites") or [] if isinstance(s, dict) and s.get("sql") and not s.get("is_test")]
        self.by_file: dict[str, list[dict]] = defaultdict(list)
        self.by_symbol: dict[str, list[dict]] = defaultdict(list)
        for s in self.sites:
            self.by_file[s["file"]].append(s)
            if s.get("symbol"):
                self.by_symbol[s["symbol"]].append(s)
        for v in self.by_file.values():
            v.sort(key=lambda s: s.get("line") or 0)

    def within(self, file: str, a: int, b: int) -> list[dict]:
        return [s for s in self.by_file.get(file, []) if a <= (s.get("line") or 0) <= b]

    def of_function(self, file: str, name: str) -> list[dict]:
        return [s for s in self.by_file.get(file, []) if s.get("symbol") == name]

    def callee(self, file: str, name: str) -> list[dict]:
        same = [s for s in self.by_file.get(file, []) if s.get("symbol") == name]
        if same:
            return same
        got = self.by_symbol.get(name) or []
        files = {s["file"] for s in got}
        return got if len(files) == 1 else []


def block_steps(block: dict, idx: Index) -> list[dict]:
    """The statements of a transaction block in order: its own lines, then the functions it hands the transaction to."""
    steps = [step_of(q) for q in idx.within(block["file"], block["line"], block.get("end_line") or block["line"])]
    for c in block.get("callees") or []:
        for q in idx.callee(block["file"], c["name"]):
            st = step_of(q)
            st["line_in_block"] = c["line"]
            st["via"] = c["name"]
            steps.append(st)
    steps.sort(key=lambda st: st.get("line_in_block") or st["line"] or 0)
    return steps


def engine_of(steps: list[dict], default: str = "") -> str:
    engines = [s["engine"] for s in steps if s.get("engine")]
    return max(set(engines), key=engines.count) if engines else default


def candidate(scenario: str, *, file: str, line: int, symbol: str, text: str, engine: str, why: str, site: dict | None = None,
              **facts) -> dict:
    c = {"id": (site or {}).get("id") or site_id("transaction", file, symbol, f"{scenario}:{text}"), "scenario": scenario, "file": file,
         "line": line, "symbol": symbol, "engine": engine, "why": why, "ask": False}
    if site is None:
        c["_query_site"] = True
    c.update(facts)
    return c


# --- the rules -------------------------------------------------------------------------------------------------------------

def sqlite_runs(inventory: dict) -> bool:
    """SQLite is an engine the application runs on: the project's engine, or one with a driver of its own among the
    dependencies (a D1 binding counts). Python's sqlite3 beside a server engine is the local or test database."""
    dflt = (inventory.get("summary") or {}).get("engine_default") or {}
    evidence = inventory.get("engine_evidence")
    if not dflt and evidence is None:
        return True       # an inventory written before these facts
    project = dflt.get("engine") or (dflt.get("choice") or {}).get("engine") or ""
    return project == "sqlite" or bool(((evidence or {}).get("sqlite") or {}).get("driver"))


def classify(sites: list[dict], inventory: dict, root: Path, catalog: dict | None = None, settings: dict | None = None) -> tuple[list[dict], dict]:
    """(candidates, counts): every rule over the kind's discovered sites and the query call sites."""
    idx = Index(inventory)
    on_sqlite = sqlite_runs(inventory)
    blocks = [s for s in sites if s.get("shape") == "tx" and not s.get("is_test")]
    opens = [s for s in sites if s.get("shape") == "sqlite_open" and not s.get("is_test")]
    rmws = [s for s in sites if s.get("shape") == "orm_rmw" and not s.get("is_test")]
    counts: dict = defaultdict(int)
    out: list[dict] = []
    seen: set = set()
    src = _Source(root, inventory)
    hooks: dict = {}

    def add(c: dict) -> None:
        key = (c["scenario"], c["file"], c["line"])
        if key in seen:
            return
        seen.add(key)
        if not (c["scenario"] == "fk_without_index" and not c.get("delete_sql")) and not c.get("runs_on_insert") and (
                ONE_OFF.search("/" + c["file"]) or oneoff.runs_alone(c["file"], idx.by_file.get(c["file"]), oneoff.hook_scripts(root, hooks))):
            counts["skipped.migrations_scripts_examples"] += 1        # run once, alone, by hand or by a deploy: nobody runs them concurrently
            return
        out.append(c)
        counts[f"candidates.{c['scenario']}"] += 1

    block_of_line: dict[tuple[str, int], dict] = {}
    for b in blocks:
        b["steps"] = block_steps(b, idx)
        b["engine"] = engine_of(b["steps"])
        counts["transactions"] += 1
        counts["transactions_with_statements"] += 1 if b["steps"] else 0
        for st in b["steps"]:
            if not st.get("via"):
                block_of_line[(b["file"], st["line"])] = b

    # queue claims and polls, from the statements themselves (in a block or not)
    for q in idx.sites:
        sql = q.get("sql") or ""
        if (q.get("statement") or "") != "select":
            continue
        lock = lock_of(sql)
        if lock in ("skip_locked", "nowait"):
            counts["already_safe.claims_skip_locked"] += 1
            continue
        if lock == "for_update" and re.search(r"\bORDER\s+BY\b", sql, re.I) and re.search(r"\bLIMIT\b", sql, re.I) and QUEUE_FILTER.search(_where(sql)) \
                and not KEY_LOOKUP.search(_where(sql)):
            b = block_of_line.get((q["file"], q["line"]))
            done = None
            for st in (b["steps"] if b else [step_of(x) for x in idx.of_function(q["file"], q.get("symbol") or "")]):
                if st["op"] == "update" and st["table"] == bare((q.get("tables") or [""])[0]) and (st["line"] or 0) > q["line"]:
                    done = st
                    break
            add(candidate("queue_claim", file=q["file"], line=q["line"], symbol=q.get("symbol") or "", text=sql, engine=q.get("engine") or "",
                          why="claims the next row with FOR UPDATE and no SKIP LOCKED: other workers wait for it", site=None,
                          select_sql=sql, done_sql=(done or {}).get("sql"), tables=[bare(t) for t in q.get("tables") or []],
                          origin_site=q.get("id"), steps=[step_of(q)] + ([done] if done else [])))
            continue
        if lock:
            continue
        m = UNMARKED.search(sql)
        if not m or not re.search(r"\bLIMIT\b|\bORDER\s+BY\b", sql, re.I):
            continue
        if m.group(1) and m.group(3).lower() != "id" and not re.search(
                rf"\bJOIN\s+{re.escape(m.group(1))}\s+(?:AS\s+)?{re.escape(m.group(2))}\s+ON\b[^()]*?\b{re.escape(m.group(2))}\.{re.escape(m.group(3))}\b", sql, re.I | re.S):
            counts["poll_join_filter_not_a_marker"] += 1     # `LEFT JOIN users u .. WHERE u.deleted_at IS NULL`: a filter, not a marker
            continue
        marker = bare(m.group(1) or m.group(4) or "") or ""
        main = bare((q.get("tables") or [""])[0])
        col = m.group(5) or m.group(6) or ""
        marks = []
        for w in idx.by_file.get(q["file"], []):
            if w is q or (w.get("statement") or "") not in ("insert", "update"):
                continue
            target = bare((w.get("writes") or w.get("tables") or [""])[0])
            if marker and target == marker and (w.get("statement") == "insert"):
                marks.append(w)
            elif not marker and target == main and w.get("statement") == "update" and col and re.search(rf"\bSET\b.*\b{re.escape(col)}\b", w.get("sql") or "", re.I | re.S):
                marks.append(w)
        if not marks:
            counts["polls_without_a_mark_in_file"] += 1
            continue
        if src.serialised(q, q["line"]):
            counts["already_safe.poll_locked_first"] += 1      # a row lock taken first (here or by every caller): one request at a time gets here
            continue
        mark = marks[0]
        same_fn = mark.get("symbol") == q.get("symbol")
        msql = mark.get("sql") or ""
        # a mark that can only succeed once (ON CONFLICT DO NOTHING, or an UPDATE guarded by the unmarked condition) is
        # safe when the code acts only after it succeeded: whether it does is a question for the agent
        guarded = bool(re.search(r"ON\s+CONFLICT\b[^;]*DO\s+NOTHING", msql, re.I)) or bool(
            col and re.search(rf"\bWHERE\b.*\b{re.escape(col)}\b", msql, re.I | re.S))
        add(candidate("poll_then_mark", file=q["file"], line=q["line"], symbol=q.get("symbol") or "", text=sql, engine=q.get("engine") or "",
                      why=("polls unmarked rows with no lock and marks them later" + ("" if same_fn else f" in {mark.get('symbol') or 'another function'}")),
                      select_sql=sql, mark_sql=mark.get("sql"), mark_line=mark.get("line"), mark_symbol=mark.get("symbol") or "",
                      tables=list(dict.fromkeys([main] + ([marker] if marker else []))), origin_site=q.get("id"), act_seen=False,
                      guarded=guarded, ask=guarded, steps=[step_of(q), {"line": None, "op": "call", "what": "act"}, step_of(mark)]))

    # read, compute, write back (SQL)
    for file, qs in idx.by_file.items():
        by_fn: dict[str, list[dict]] = defaultdict(list)
        for q in qs:
            by_fn[q.get("symbol") or ""].append(q)
        for fn, group in by_fn.items():
            if not fn:
                continue
            for r in group:
                if (r.get("statement") or "") != "select" or lock_of(r.get("sql") or "") or not RMW_KEYED.search(r.get("sql") or ""):
                    continue
                t = bare((r.get("tables") or [""])[0])
                for w in group:
                    if (w.get("line") or 0) <= (r.get("line") or 0) or (w.get("statement") or "") != "update" or bare((w.get("writes") or [""])[0]) != t:
                        continue
                    sm = SET_PARAM.search(w.get("sql") or "")
                    if not sm:
                        continue
                    read_cols = re.split(r"\bFROM\b", r.get("sql") or "", flags=re.I)[0]
                    star = bool(re.search(r"\bSELECT\s+(?:DISTINCT\s+)?(?:[\w\".]+\.)?\*", read_cols, re.I))
                    # a Python ORM's save writes `col = «obj.col»` for the fields the object holds: no value computed in
                    # the statement (the object form below reads the source for that)
                    hit = [(c, v) for c, v in RMW_SET.findall(sm.group(1))
                           if (re.search(rf"\b{re.escape(c)}\b", read_cols) or star and v.startswith("«"))
                           and not (v.startswith("«") and _same_field(v[1:-1], c) and r.get("language") == "python")]
                    if not hit or not RMW_KEYED.search(w.get("sql") or ""):
                        continue
                    # the write checks the value it replaces (`AND col = <the value read>`, `AND col IS NULL`, `AND col =
                    # 'open'`): a second writer finds no row, nothing is lost
                    if any(re.search(rf"\b{re.escape(c)}\"?\s*(?:=\s*(?:{RMW_PARAM}|'|\d)|IS\s+NULL\b|IN\s*\()", _where(w.get("sql") or ""), re.I)
                           for c in re.findall(r"\b(\w+)\"?\s*=", sm.group(1))):
                        counts["already_safe.rmw_compare_and_set"] += 1
                        break
                    if any((q.get("statement") or "") == "select" and bare((q.get("tables") or [""])[0]) == t
                           and (r.get("line") or 0) < (q.get("line") or 0) < (w.get("line") or 0) for q in group):
                        break               # a later read of the table is the one whose value is written
                    b = block_of_line.get((file, r["line"]))
                    if b and (b.get("isolation") or "").startswith(("SERIALIZABLE", "REPEATABLE")):
                        counts["already_safe.rmw_serializable"] += 1
                        continue
                    if src.locked_before(r, w["line"]):
                        counts["already_safe.rmw_locked_first"] += 1
                        break
                    if _wrapped_strict(src, file, src.lines(file), src.start_of(r) - 1, int(r["line"]) - 1):
                        counts["already_safe.rmw_helper_isolation"] += 1      # a transaction helper sets RepeatableRead (and retries)
                        break
                    # an ORM's «expression» says what is written: from the read when it names the column of the row the
                    # read was bound to, the whole row, or a variable computed from them; else it is not this shape. A
                    # placeholder says nothing: a counter-like column is measured, the others asked
                    from_read = [c for c, v in hit if v.startswith("«") and src.from_read(r, w["line"], v[1:-1], c)]
                    hit = [(c, v) for c, v in hit if not v.startswith("«") or c in from_read]
                    if not hit:
                        counts["rmw_value_not_from_read"] += 1
                        continue
                    col = from_read[0] if from_read else hit[0][0]
                    if not from_read and not COUNTER.search(col) and not KEYED.search(r.get("sql") or ""):
                        counts["rmw_value_not_from_read"] += 1      # an ORM read, a value the write's placeholder does not show
                        continue
                    add(candidate("read_modify_write", file=file, line=r["line"], symbol=fn, text=(r.get("sql") or "") + (w.get("sql") or ""),
                                  engine=r.get("engine") or "", why=f"reads {t}.{col} and writes it back from the application"
                                  + (" (the value written is computed from the row read)" if from_read else ""),
                                  read_sql=r.get("sql"), write_sql=w.get("sql"), column=col, tables=[t], origin_site=r.get("id"),
                                  ask=not (from_read or COUNTER.search(col)),
                                  steps=[step_of(r), {"line": None, "op": "other", "what": "compute"}, step_of(w)]))
                    break
    models, model_cols = _orm_tables(inventory)
    for s in rmws:
        if src.locked_before({"file": s["file"], "line": s["line"], "language": s.get("language") or "python"}, int(s["line"]) + 1):
            counts["already_safe.rmw_locked_first"] += 1        # a helper locked a row first (the shape reads one function)
            continue
        # the statements the ORM sends for the load and the save, when its model names one table: measured on them
        table = models.get(str(s.get("model") or "").lower(), "")
        col = (model_cols.get(table) or {}).get(_norm(s.get("field") or ""))
        sql = _orm_rmw_sql(table, col, s.get("var") or "obj", inventory, catalog) if table and col else None
        add(candidate("read_modify_write", file=s["file"], line=s["line"], symbol=s.get("symbol") or "", text=f"{s.get('model')}.{s.get('field')}",
                      engine="", why=f"reads a {s.get('model')}, changes {s.get('field')} from its own value and saves it, unlocked",
                      site=s, tables=[bare(table or s.get("model") or "")], column=col or s.get("field"), orm=True,
                      **({"read_sql": sql[0], "write_sql": sql[1]} if sql else {}),
                      steps=[{"line": s["line"], "op": "select", "table": bare(s.get("model") or "")},
                             {"line": s.get("inc_line"), "op": "other", "what": "compute"},
                             {"line": s.get("end_line"), "op": "update", "table": bare(s.get("model") or "")}]))
    # the same, on an object loaded in another function (a parameter) or reached through a relationship
    for c in orm_rmw_elsewhere(inventory, src, catalog, counts):
        add(c)
    for c in sql_rmw_elsewhere(idx, inventory, src, catalog, blocks, counts):
        add(c)

    # transactions: a call inside after a lock; opposite lock orders; SQLite deferred read-then-write
    write_orders: list[tuple[dict, list[str]]] = []
    for b in blocks:
        steps, calls = b["steps"], b.get("calls") or []
        eng = b.get("engine") or ""
        locked = [st for st in steps if st["op"] in ("update", "delete") or st["lock"] in ("for_update", "for_share")
                  or (eng == "sqlite" and is_write(st))]
        call = next((c for c in calls if any((st.get("line_in_block") or st["line"] or 0) < c["line"] for st in locked)), None)
        if calls:
            counts["transactions_with_a_call_inside"] += 1
        if call and locked:
            first = next(st for st in locked if (st.get("line_in_block") or st["line"] or 0) < call["line"])
            add(candidate("call_in_transaction", file=b["file"], line=b["line"], symbol=b.get("symbol") or "", text=f"{b['line']}:{call['text']}",
                          engine=eng, why=f"holds a row lock ({first['op']} {first['table']}) across {call['what']} at line {call['line']}",
                          site=b, write_sql=first["sql"] if first["op"] == "update" else None, call=call, begin_mode=b.get("begin_mode") or "",
                          tables=[first["table"]], steps=_with_calls(steps, calls)))
        # rows that already exist are what two transactions can wait on each other for: updates and deletes (an insert
        # of a new row waits on nobody); migrations run once, alone
        writes = [st["table"] for st in steps if st["op"] in ("update", "delete") and st["table"] and st.get("engine") in ("postgres", "")
                  and "/migrations/" not in "/" + b["file"]]
        order = list(dict.fromkeys(writes))
        if len(order) >= 2:
            write_orders.append((b, order))
        ups = [st for st in steps if st["op"] == "update"]
        # a lock taken before the block's first update (a lease or parent row FOR UPDATE, an advisory lock; here or by
        # every caller): the transactions that reach these writes run one at a time, no order can cross
        first_up = _first_write_line(steps)
        if first_up and len(ups) >= 2 and src.serialised({"file": b["file"], "line": b["line"], "language": b.get("language") or "python"}, first_up):
            counts["already_safe.lock_order_locked_first"] += 1
            ups = []
        for i in range(len(ups)):
            for j in range(i + 1, len(ups)):
                ki, kj = KEYED.search(ups[i]["sql"]), KEYED.search(ups[j]["sql"])
                # two direct updates of one table, on its key, one after the other (not two arms of a switch through a callee)
                if ups[i]["table"] == ups[j]["table"] and not ups[i].get("via") and not ups[j].get("via") and ki and kj \
                        and ki.group(1) == kj.group(1) and ups[i]["line"] != ups[j]["line"] and eng in ("postgres", ""):
                    if src.same_values(b["file"], ups[i], ups[j], idx):
                        counts["lock_order_same_row"] += 1      # both bound to the same values: one row, not two
                        continue
                    add(candidate("lock_order", file=b["file"], line=b["line"], symbol=b.get("symbol") or "", text=f"self:{ups[i]['sql']}",
                                  engine=eng, why=f"updates two rows of {ups[i]['table']} in the order the caller gives them",
                                  site=b, update_sql=ups[i]["sql"], tables=[ups[i]["table"]], ask=True, steps=_with_calls(steps, calls)))
        if eng == "sqlite" and not on_sqlite:
            counts["skipped.sqlite_not_the_application_engine"] += 1
        elif eng == "sqlite" and b.get("begin_mode") not in ("IMMEDIATE", "EXCLUSIVE"):
            first_w = next((k for k, st in enumerate(steps) if is_write(st)), None)
            if first_w is not None and any(st["op"] == "select" for st in steps[:first_w]):
                op = _nearest_open(opens, b["file"])
                if op and op.get("txlock") in ("immediate", "exclusive"):
                    counts["already_safe.sqlite_txlock"] += 1
                else:
                    add(candidate("sqlite_deferred_begin", file=b["file"], line=b["line"], symbol=b.get("symbol") or "", text=f"{b['line']}",
                                  engine="sqlite", why="a deferred transaction reads, then writes: a second writer gets SQLITE_BUSY at once",
                                  site=b, wal=(op or {}).get("wal"), busy_timeout_ms=(op or {}).get("busy_timeout_ms"),
                                  tables=[st["table"] for st in steps if st["table"]][:3], steps=_with_calls(steps, calls)))
    pairs: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for b, order in write_orders:
        for i in range(len(order)):
            for j in range(i + 1, len(order)):
                pairs[(order[i], order[j])].append(b)
    for (x, y), bs in pairs.items():
        if x < y and (y, x) in pairs:
            a, b = bs[0], pairs[(y, x)][0]
            if a.get("engine") not in ("postgres", "") or b.get("engine") not in ("postgres", ""):
                continue
            if all((w := _first_write_line(blk["steps"])) and src.serialised({"file": blk["file"], "line": blk["line"], "language": blk.get("language") or "python"}, w)
                   for blk in (a, b)):
                counts["already_safe.lock_order_locked_first"] += 1
                continue
            ux = next((st for st in a["steps"] if st["op"] == "update" and st["table"] == x), None)
            add(candidate("lock_order", file=a["file"], line=a["line"], symbol=a.get("symbol") or "", text=f"{x}>{y}|{b['file']}:{b['line']}",
                          engine=a.get("engine") or "", why=f"writes {x} then {y}; {b['file']}:{b['line']} writes {y} then {x}",
                          site=a, update_sql=(ux or {}).get("sql"), other={"file": b["file"], "line": b["line"], "symbol": b.get("symbol") or ""},
                          tables=[x, y], ask=True, steps=_with_calls(a["steps"], a.get("calls") or [])))

    # foreign keys without an index, when the parent is deleted
    for c in fk_candidates(inventory, root, idx, catalog):
        add(c)
    # one write that locks many rows in the caller's list order (rows_order.py)
    from .rows_order import candidates as row_order_candidates
    for c in row_order_candidates(idx.sites, candidate, blocks, src, counts):
        add(c)
    # a keyed read, then an insert of that key, with nothing that makes the key unique (check_insert.py)
    from .check_insert import candidates as check_insert_candidates
    for c in check_insert_candidates(idx, inventory, blocks, root, catalog, candidate, counts):
        add(c)
    # the last number + 1 (next_number.py)
    from .next_number import candidates as next_number_candidates
    for c in next_number_candidates(idx, inventory, blocks, src, catalog, candidate, counts):
        add(c)
    # one row read by key, its status tested, acted on, the status set after, nothing claimed (claim.py)
    from .claim import candidates as claim_candidates
    for c in claim_candidates(idx, inventory, root, candidate, counts):
        add(c)
    # a value read, checked in the application, then debited by a write that does not check it (checked_debit.py)
    from .checked_debit import candidates as debit_candidates
    for c in debit_candidates(idx, inventory, blocks, src, catalog, candidate, counts):
        add(c)
    # SQLite opened without WAL or a busy timeout, when the repository writes SQLite
    sqlite_writes = [q for q in idx.sites if (q.get("engine") or "") == "sqlite" and (q.get("statement") or "") in ("insert", "update", "delete")]
    for o in opens:
        counts["sqlite_opens"] += 1
        if not on_sqlite:
            counts["skipped.sqlite_not_the_application_engine"] += 1
            continue
        if o.get("read_only") or re.search(r"mode=ro\b|read_?only|SQLITE_OPEN_READONLY|immutable=1", o.get("text") or "", re.I):
            counts["sqlite_opens_read_only"] += 1
            continue
        pooled = o.get("pool_settings") or []
        safe = o.get("wal") and ((o.get("busy_timeout_ms") or 0) > 0 or o.get("busy_set"))
        ignored = o.get("ignored_keys") or []
        if safe and not pooled and not ignored:
            counts["already_safe.sqlite_wal_and_timeout"] += 1
            continue
        if not sqlite_writes:
            continue
        on_one = "; ".join(f"PRAGMA {p['setting']}{' = ' + p['value'] if p['value'] else ''} at :{p['line']} runs on one connection of a pool of "
                           + (f"{p['pool_size']}" if p["pool_size"] else "no limit") + f" ({p['size_basis']}); the others never get it"
                           + (f"; :{p['model_line']} applies settings to every connection" if p.get("model_line") else "") for p in pooled)
        # DSN keys of another driver's dialect are not set: WAL and the busy timeout are measured, the others are flags
        unread = f"{o.get('driver')} does not read {', '.join(ignored)}: another driver's DSN keys, so not set" if ignored else ""
        if safe and not pooled:
            counts["sqlite_dsn_keys_not_read"] += 1
            add(candidate("sqlite_no_wal_timeout", file=o["file"], line=o["line"], symbol=o.get("symbol") or "", text=o.get("text") or "",
                          engine="sqlite", why=unread, site=o, wal=o.get("wal"), busy_timeout_ms=o.get("busy_timeout_ms"), tables=[], steps=[],
                          how=f"with DSN settings {o.get('driver')} does not read", flag={"ignored_dsn_keys": ignored, "driver": o.get("driver")}))
            continue
        if safe:
            # the code asks for a setting that one connection of N has: a fact, not measured (synchronous and the others
            # are a trade-off or a correctness choice of the code, never a win)
            counts["sqlite_setting_on_one_pooled_connection"] += 1
            add(candidate("sqlite_no_wal_timeout", file=o["file"], line=o["line"], symbol=o.get("symbol") or "", text=o.get("text") or "",
                          engine="sqlite", why=on_one, site=o, wal=o.get("wal"), busy_timeout_ms=o.get("busy_timeout_ms"), tables=[], steps=[],
                          how=f"with {', '.join(dict.fromkeys(p['setting'] for p in pooled))} set on one pooled connection",
                          flag={"pooled_settings": pooled}))
            continue
        add(candidate("sqlite_no_wal_timeout", file=o["file"], line=o["line"], symbol=o.get("symbol") or "", text=o.get("text") or "",
                      engine="sqlite", why=("opened without WAL" if not o.get("wal") else "WAL")
                      + (" and without a busy timeout" if not o.get("busy_timeout_ms") else f", busy timeout {o['busy_timeout_ms']} ms")
                      + (f"; {on_one}" if on_one else "") + (f"; {unread}" if unread else ""),
                      site=o, wal=o.get("wal"), busy_timeout_ms=o.get("busy_timeout_ms"), tables=[], steps=[],
                      # the settings are facts; whether two connections or processes write this file at once is not
                      ask=True))
    return out, dict(counts)


def _first_write_line(steps: list[dict]) -> int | None:
    """The block's line of its first update or delete (a callee's: the line that calls it)."""
    return min((st.get("line_in_block") or st["line"] for st in steps if st["op"] in ("update", "delete") and (st.get("line_in_block") or st.get("line"))),
               default=None)


def _with_calls(steps: list[dict], calls: list[dict]) -> list[dict]:
    out = [dict(st) for st in steps] + [{"line": c["line"], "op": "call", "what": c["what"], "via": c.get("via")} for c in calls]
    out.sort(key=lambda st: st.get("line_in_block") or st.get("line") or 0)
    return out[:24]


# --- read-modify-write on an object loaded elsewhere ------------------------------------------------------------------------
# The object's row was read in another function (it is a parameter: the caller loaded it) or reached through a
# relationship of a loaded object (`for item in order.items: item.product.stock -= n`); its field is changed from its
# own value and written back whole. Precision: the function or a caller takes a lock or a strict isolation first (a
# transaction helper that sets RepeatableRead counts): skipped.
PY_PARAM = re.compile(r"(\w+)\s*:\s*(?:Optional\[\s*)?['\"]?([A-Z]\w*)['\"]?\s*(?:\]\s*)?(?:=[^,)]*)?(?=[,)]|$)")
PY_REL = re.compile(r"^\s*(\w+)\s*=\s*(\w+)\.(\w+)\s*$")
PY_LOOP = re.compile(r"^\s*(?:async\s+)?for\s+(\w+)\s+in\s+(\w+)\.(\w+)(?:\.(?:all|select_related|prefetch_related|filter|order_by)\([^)]*\))*\s*:")
PY_QS = re.compile(r"^\s*(\w+)\s*=\s*(?:await\s+)?([A-Z]\w*)\.objects\.(?:filter|all|select_related|prefetch_related|exclude)\(")
PY_LOOP_VAR = re.compile(r"^\s*(?:async\s+)?for\s+(\w+)\s+in\s+(\w+)(?:\.\w+\([^)]*\))*\s*:")
PY_INC_REL = re.compile(r"^\s*(\w+)\.(\w+)\.(\w+)\s*(?:\+=|-=)")
PY_CAST_INC = re.compile(r"^\s*(\w+)\.(\w+)\s*=\s*(?:float|int|Decimal|round)\(\s*\1\.\2\s*\)\s*[-+]")
# a lock or a strict isolation a caller takes, or a transaction helper sets
STRICT = re.compile(r"select_for_update|with_for_update|\bFOR\s+(?:NO\s+KEY\s+)?UPDATE\b|\.for\(\s*['\"]update|forUpdate|advisory_?lock|"
                    r"pg_advisory|isolation_?level\s*[:=]\s*['\"]?(?:SERIALIZABLE|REPEATABLE)|\b(?:RepeatableRead|Serializable)\b|"
                    r"REPEATABLE\s+READ|ISOLATION\s+LEVEL\s+SERIALIZABLE|LockingStrengthUpdate|Locking\{", re.I)


def _norm(name: str) -> str:
    return (name or "").replace("_", "").lower()


def _orm_tables(inventory: dict) -> tuple[dict, dict]:
    """({model name lowercased: table}, {table: {column normalised: column}})."""
    models, cols = {}, {}
    for t in (inventory or {}).get("tables") or []:
        name = str(t.get("name") or "")
        if not name:
            continue
        cols[name] = {_norm(c.get("name")): c.get("name") for c in t.get("columns") or [] if c.get("name")}
        mdl = str((t.get("orm") or {}).get("model") or "")
        if mdl and " " not in mdl:
            models.setdefault(mdl.split(".")[-1].lower(), name)
    return models, cols


def _rel_table(var: str, attr: str, field: str, models: dict, cols: dict) -> str:
    """The one table with the field whose model or name the variable or the relationship names (`variant` ->
    ProductVariant, `product` -> products)."""
    have = [t for t, cs in cols.items() if _norm(field) in cs]
    inv = {t: m for m, t in models.items()}
    hits = []
    for t in have:
        names = {_norm(inv.get(t, "")), _norm(t), _norm(t).rstrip("s")}
        if any(n and (n.endswith(_norm(var)) or n.endswith(_norm(attr).rstrip("s"))) for n in names):
            hits.append(t)
    return hits[0] if len(hits) == 1 else ""


def _callers_strict(src, name: str, files: list[str], lang: str, count: list | None = None) -> bool:
    """Some caller of the function takes a lock or a strict isolation in its own body (`count`: [calls found])."""
    call = re.compile(rf"(?<![\w$]){re.escape(name)}\s*\(")
    found = 0
    for file in files:
        lines = src.lines(file)
        hits = [i for i, ln in enumerate(lines) if call.search(ln) and not shapes.FN.get(lang, re.compile("$^")).match(ln)]
        if not hits:
            continue
        found += len(hits)
        funcs = shapes.functions(lines, lang)
        for i in hits:
            f = shapes.enclosing(funcs, i)
            if f and any(STRICT.search(ln) for ln in lines[f["start"]:i + 1]):
                return True
    if count is not None:
        count.append(found)
    return False


def _wrapped_strict(src, file: str, lines: list[str], start: int, line0: int) -> bool:
    """The statement runs in a callback handed to a transaction helper (`helper(db, async (tx) => ...)`) whose
    definition, in this file or the module it is imported from, sets a strict isolation or a lock."""
    for i in range(min(line0, len(lines) - 1), max(min(start, line0 - 30), 0) - 1, -1):
        m = re.search(r"(?<![\w$.])(\w+)\s*\(\s*[\w$.]*\s*,\s*(?:async\s*)?(?:\(\s*\w*\s*\)|\w+)\s*=>", lines[i])
        if not m:
            continue
        name = m.group(1)
        text = "\n".join(lines)
        imp = re.search(rf"import\s*\{{[^}}]*\b{re.escape(name)}\b[^}}]*\}}\s*from\s*['\"]([^'\"]+)['\"]", text)
        body = text if re.search(rf"(?:function\s+{re.escape(name)}\b|(?:const|let)\s+{re.escape(name)}\s*=)", text) else ""
        if imp and not body:
            spec = imp.group(1)
            base = (Path(file).parent / spec) if spec.startswith(".") else Path(re.sub(r"^[@~]/", "", spec))
            for cand in (str(base), "src/" + str(base)):
                for ext in (".ts", ".tsx", ".js", "/index.ts", "/index.js"):
                    got = src.lines(re.sub(r"^\./", "", str(Path(cand + ext))))
                    if got:
                        body = "\n".join(got)
                        break
                if body:
                    break
        if body and STRICT.search(body):
            return True
    return False


def orm_rmw_elsewhere(inventory: dict, src, catalog: dict | None, counts: dict) -> list[dict]:
    """Python ORM objects loaded elsewhere: a field changed from its own value and saved (read_modify_write)."""
    from .next_number import _py_files
    models, cols = _orm_tables(inventory)
    out = []
    files = _py_files(src)
    for file in files:
        lines = src.lines(file)
        text = "\n".join(lines)
        if not re.search(r"\.save\(|\.commit\(|\.flush\(", text) or not re.search(r"\.\w+\s*[-+]=|=\s*(?:float|int|Decimal|round)\(", text):
            continue
        for f in shapes.functions(lines, "python"):
            body = lines[f["start"]:f["end"] + 1]
            joined = "\n".join(body)
            if shapes.PY_SFU.search(joined):
                continue
            head = joined[:joined.find(":\n") + 1] if ":\n" in joined else body[0]
            objs: dict[str, tuple] = {}
            for m in PY_PARAM.finditer(head):
                if m.group(1) not in ("self", "cls") and m.group(2).lower() in models:
                    objs[m.group(1)] = ("param", models[m.group(2).lower()], m.group(2))
            loaded, lists = set(), {}
            for k, ln in enumerate(body[1:], 1):
                g = shapes.PY_GET.match(ln) or shapes.SA_GET.match(ln)
                if g:
                    loaded.add(g.group(1))
                    objs.pop(g.group(1), None)        # a load in this function: the object form of discovery (orm_rmw)
                    continue
                q = PY_QS.match(ln)
                if q and q.group(2).lower() in models:
                    lists[q.group(1)] = q.group(2)          # rows read as a list: each one a loaded object
                    continue
                r = PY_REL.match(ln) or PY_LOOP.match(ln)
                if r and (r.group(2) in objs or r.group(2) in loaded):
                    objs[r.group(1)] = ("rel", r.group(2), r.group(3))
                    continue
                r = PY_LOOP_VAR.match(ln)
                if r and r.group(2) in lists:
                    loaded.add(r.group(1))
                    continue
                m = shapes.PY_INC.match(ln) or PY_CAST_INC.match(ln)
                d2 = None if m else PY_INC_REL.match(ln)
                if d2 and (d2.group(1) in objs or d2.group(1) in loaded):
                    # `item.product.stock -= n`: the related object reached through a loaded one
                    objs[f"{d2.group(1)}.{d2.group(2)}"] = ("rel", d2.group(1), d2.group(2))
                    m = d2
                    var, field = f"{d2.group(1)}.{d2.group(2)}", d2.group(3)
                elif not m or m.group(1) not in objs:
                    continue
                else:
                    var, field = m.group(1), m.group(2)
                how = objs[var]
                save = next((j for j in range(k + 1, len(body)) if shapes.SA_COMMIT.match(body[j])
                             or re.match(rf"^\s*(?:await\s+)?{re.escape(var)}\.a?save\(", body[j])), None)
                if save is None:
                    counts["rmw_elsewhere_not_saved_here"] += 1
                    continue
                table = how[1] if how[0] == "param" else _rel_table(var, how[2], field, models, cols)
                col = (cols.get(table) or {}).get(_norm(field))
                if not table or not col:
                    counts["rmw_elsewhere_table_not_resolved"] += 1
                    continue
                calls: list = []
                if _callers_strict(src, f["name"], files, "python", calls):
                    counts["already_safe.rmw_caller_locked"] += 1
                    continue
                if how[0] == "param" and not calls[0]:
                    counts["rmw_elsewhere_no_caller"] += 1         # nothing loads it and calls this: not run
                    continue
                sql = _orm_rmw_sql(table, col, var, inventory, catalog)
                if sql is None:
                    counts["rmw_elsewhere_not_a_number"] += 1
                    continue
                where = (f"a parameter ({var}: {how[2]}): the caller loaded it" if how[0] == "param"
                         else f"reached through {how[1]}.{how[2]}")
                out.append(candidate("read_modify_write", file=file, line=f["start"] + k + 1, symbol=f["name"], text=f"elsewhere:{table}.{col}",
                                     engine="", why=f"changes {table}.{col} of an object loaded elsewhere, {where}, from its own value "
                                     "and saves it, unlocked", tables=[bare(table)], column=col, orm=True, read_sql=sql[0], write_sql=sql[1],
                                     steps=[{"line": None, "op": "select", "table": bare(table), "what": "loaded elsewhere"},
                                            {"line": f["start"] + k + 1, "op": "other", "what": "compute"},
                                            {"line": f["start"] + save + 1, "op": "update", "table": bare(table)}]))
    return out


def _derived(lines: list[str], expr: str, var: str, col: str, depth: int = 3) -> bool:
    """The expression is computed from `var.col` (not the bare field itself), directly or through locals last assigned
    before (`newQty = prevQty - qty`, `prevQty = item.quantityOnHand`)."""
    want = _norm(col)
    for m in re.finditer(rf"(?<![\w$.]){re.escape(var)}\s*(?:\?\.|\.)\s*([\w$]+)", expr):
        if _norm(m.group(1)) == want:
            return expr.strip() != m.group(0).strip() or depth < 3
    if depth == 0:
        return False
    for ident in set(re.findall(r"(?<![\w$.])([A-Za-z_$][\w$]*)", expr)) - {var}:
        last = None
        for ln in lines:
            m = re.match(rf"\s*(?:const|let|var)?\s*{re.escape(ident)}\s*(?::[^=]+)?[-+*/]?=(?![=>])(.*)", ln)
            if m:
                last = m.group(1)
        if last is not None and _derived(lines, last, var, col, depth - 1):
            return True
    return False


def sql_rmw_elsewhere(idx: Index, inventory: dict, src, catalog: dict | None, blocks: list[dict], counts: dict) -> list[dict]:
    """An UPDATE keyed by an object's key (`WHERE id = «item.id»`) that writes a column computed from the object's own
    field (`«newQty»`, newQty from item.quantityOnHand), the object not read in this function (a parameter: the caller
    loaded it). Python's ORM saves are the object form's (orm_rmw_elsewhere)."""
    from .bind import definition
    out = []
    for file, qs in idx.by_file.items():
        for w in qs:
            if (w.get("statement") or "") != "update" or not w.get("symbol") or (w.get("engine") or "") not in ("postgres", "") \
                    or (w.get("language") or "") == "python":
                continue
            sql = w.get("sql") or ""
            km = re.search(r"\bWHERE\b.*?\"?(\w+)\"?\s*=\s*«\s*([A-Za-z_$][\w$]*)\s*(?:\?\.|\.)\s*([\w$]+)\s*»", sql, re.I | re.S)
            sm = SET_PARAM.search(sql)
            if not km or not sm:
                continue
            T, key, var = bare((w.get("writes") or w.get("tables") or [""])[0]), km.group(1), km.group(2)
            group = idx.of_function(file, w["symbol"])
            if any((q.get("statement") or "") == "select" and bare((q.get("tables") or [""])[0]) == T and (q.get("line") or 0) < (w.get("line") or 0)
                   for q in group):
                continue                    # read in this function: the form above
            lines = src.lines(file)
            start = src.start_of(w) - 1
            if start >= int(w["line"]) - 1:         # a signature the function reader missed (an object type over lines)
                short = re.escape(w["symbol"].split(".")[-1])
                start = next((i for i in range(int(w["line"]) - 2, max(-1, int(w["line"]) - 300), -1)
                              if re.search(rf"\b(?:function\s*\*?\s*{short}\b|(?:const|let)\s+{short}\s*=|def\s+{short}\b|fn\s+{short}\b|func\s+{short}\b)", lines[i])),
                             max(0, int(w["line"]) - 80))
            fn = lines[start:int(w["line"]) - 1]
            if any(re.search(rf"(?<![\w$.])(?:\[\s*{re.escape(var)}\b[^\]]*\]|{re.escape(var)}|\{{[^}}]*\bdata\s*:\s*{re.escape(var)}\b[^}}]*\}})\s*(?::[^=]+)?=\s*(?:await\b|\w+\.(?:query|select|find)\w*)", ln)
                   for ln in fn):
                continue                    # bound to a read here (one discovery did not list)
            hit = [c for c, v in RMW_SET.findall(sm.group(1)) if v.startswith("«") and _derived(fn, v[1:-1], var, c)]
            if not hit:
                continue
            col = hit[0]
            d = definition(T, inventory, catalog, "postgres") or {}
            cdef = next((x for x in d.get("columns") or [] if x["name"].lower() == col.lower()), None)
            if cdef is None or cdef["family"] != "int":
                counts["rmw_elsewhere_not_a_number"] += 1
                continue
            b = next((b for b in blocks if b["file"] == file and int(b["line"]) <= int(w["line"]) <= int(b.get("end_line") or b["line"])), None)
            lang = w.get("language") or "typescript"
            if b and (b.get("isolation") or "").upper().startswith(("SERIALIZABLE", "REPEATABLE")) or src.locked_before(w, w["line"]) \
                    or _wrapped_strict(src, file, lines, start, int(w["line"]) - 1) or _callers_strict(src, w["symbol"].split(".")[-1], list(idx.by_file), lang):
                counts["already_safe.rmw_caller_locked"] += 1
                continue
            read = f'SELECT "{col}" FROM "{T}" WHERE "{key}" = «{km.group(2)}.{km.group(3)}»'
            out.append(candidate("read_modify_write", file=file, line=w["line"], symbol=w["symbol"], text=f"elsewhere:{sql}",
                                 engine=w.get("engine") or "", why=f"writes {T}.{col} computed from {var}.{col}, an object loaded elsewhere "
                                 "(not read in this function), keyed by its id: unlocked", read_sql=read, write_sql=sql, column=col,
                                 tables=[T], origin_site=w.get("id"),
                                 steps=[{"line": None, "op": "select", "table": T, "what": "loaded elsewhere"},
                                        {"line": None, "op": "other", "what": "compute"}, step_of(w)]))
    return out


def _orm_rmw_sql(table: str, col: str, var: str, inventory: dict, catalog: dict | None) -> tuple[str, str] | None:
    """The statements an ORM sends for an object's load and save of one numeric field, by the row's key."""
    from .bind import definition
    d = definition(table, inventory, catalog, "postgres") or {}
    pk = [c for c in d.get("columns") or [] if c.get("pk")]
    c = next((x for x in d.get("columns") or [] if x["name"].lower() == col.lower()), None)
    if len(pk) != 1 or c is None or c["family"] != "int":
        return None
    k = pk[0]["name"]
    return (f'SELECT "{col}" FROM "{table}" WHERE "{k}" = «{var}.{k}»',
            f'UPDATE "{table}" SET "{col}" = «{var}.{col} + delta» WHERE "{k}" = «{var}.{k}»')


def _same_field(slot: str, col: str) -> bool:
    m = re.fullmatch(r"\s*[\w$.]*\.([\w$]+)\s*", slot)
    return bool(m) and m.group(1).replace("_", "").lower() == col.replace("_", "").lower()


class _Source:
    """The repository's source around a statement, read once per file."""

    def __init__(self, root: Path, inventory: dict | None = None):
        self.root, self.texts, self.funcs = Path(root), {}, {}
        # the functions the inventory shows taking a row or table lock (`lock_account`: SELECT .. FOR UPDATE): a call of
        # one before the read is a lock the function takes, as an inline FOR UPDATE is
        sites = [s for s in (inventory or {}).get("call_sites") or [] if isinstance(s, dict) and not s.get("is_test") and s.get("symbol")]
        files: dict[str, set] = defaultdict(set)        # a name defined in two files is not known to be the locking one
        for s in sites:
            files[s["symbol"].split(".")[-1]].add(s.get("file"))
        # a lease taken by compare-and-set (`SET lease_until = .. WHERE lease_until <= now()`) excludes a second worker
        # as a row lock does, for longer than one transaction
        locking = re.compile(r"\bFOR\s+(?:NO\s+KEY\s+)?UPDATE\b|\bLOCK\s+TABLE\b|advisory\w*lock", re.I)
        lease = re.compile(r"\bSET\b[^;]*\b\w*(?:lease|locked|claimed)\w*\s*=[^;]*\bWHERE\b[^;]*\b\w*(?:lease|locked|claimed)\w*\s*"
                           r"(?:<=?\s*(?:now\s*\(\s*\)|clock_timestamp\s*\(\s*\)|current_timestamp|\$\d+|\?|%s|:\w+)|IS\s+NULL)", re.I | re.S)
        self.lockers = sorted({n for s in sites for n in [s["symbol"].split(".")[-1]] if len(files[n]) == 1 and locking.search(s.get("sql") or "")})
        self.locker_call = re.compile(r"(?<![\w$])(?:" + "|".join(map(re.escape, self.lockers)) + r")\s*\(") if self.lockers else None
        # a name defined in several files locks when the definition in the caller's own directory (a Go package, a
        # module's folder) is the locking one: `lock(ctx, tx, ...)` beside the store that calls it. kind: "lock" (a row
        # or advisory lock: held only in the transaction it is handed), "lease"
        self.dir_lockers: dict[str, dict[str, str]] = defaultdict(dict)
        for s in sites:
            n = s["symbol"].split(".")[-1].strip("()*")
            sql = s.get("sql") or ""
            kind = "lock" if locking.search(sql) else "lease" if lease.search(sql) else ""
            if kind and re.fullmatch(r"\w+", n):
                d = str(s.get("file") or "").rsplit("/", 1)[0]
                if self.dir_lockers[d].get(n) != "lock":
                    self.dir_lockers[d][n] = kind
        self.by_lang: dict[str, list[str]] = {}
        self.caller_memo: dict = {}

    def lines(self, file: str) -> list[str]:
        if file not in self.texts:
            try:
                self.texts[file] = (self.root / file).read_text(errors="replace").splitlines()
            except (OSError, TypeError):
                self.texts[file] = []
        return self.texts[file]

    def start_of(self, q: dict) -> int:
        """The 1-based first line of the function holding the statement."""
        if q["file"] not in self.funcs:
            self.funcs[q["file"]] = shapes.functions(self.lines(q["file"]), q.get("language") or "")
        f = shapes.enclosing(self.funcs[q["file"]], int(q["line"]) - 1)
        return f["start"] + 1 if f else int(q["line"])

    def locked_before(self, q: dict, upto: int, strict: bool = False) -> bool:
        """A lock the function takes from its start to line `upto` (excluded): FOR UPDATE, an advisory lock, a helper.
        `strict`: a helper's row or advisory lock counts only when the call hands it the transaction (`lock(ctx, tx, ..)`,
        `lock_row(conn, ..)`): a helper on its own connection commits, and its lock is gone before the caller goes on.
        A lease (a row claimed by compare-and-set) always counts."""
        lines = self.lines(q["file"])
        near = self.dir_lockers.get(str(q["file"]).rsplit("/", 1)[0]) or {}
        for ln in lines[self.start_of(q) - 1:max(int(upto) - 1, 0)]:
            if LOCK_TAKEN.search(ln):
                return True
            if re.match(r"\s*(?:async\s+)?(?:def|func)\s", ln):
                continue
            names = [(m.group(1), m.end()) for m in re.finditer(r"(?<![\w$])(\w+)\s*\(", ln)]
            for n, at in names:
                kind = near.get(n) or ("lock" if n in self.lockers else "")
                if not kind:
                    continue
                if kind == "lease" or not strict or re.search(r"\b(?:\w*tx|txn|trx|conn|connection|cur|cursor|session)\b", ln[at:], re.I):
                    return True
        return False

    def body_sorts(self, q: dict, name: str) -> bool:
        """A function `name` of the repository (its file's directory first, then anywhere in the language) whose body sorts."""
        from .rows_order import SORTS
        lang = q.get("language") or "python"
        d = str(q["file"]).rsplit("/", 1)[0]
        files = sorted(self._files(lang), key=lambda f: f.rsplit("/", 1)[0] != d)
        for rel in files:
            lines = self.lines(rel)
            if rel not in self.funcs:
                self.funcs[rel] = shapes.functions(lines, lang)
            for f in self.funcs[rel]:
                if f.get("name") == name:
                    return any(SORTS.search(ln) for ln in lines[f["start"] + 1:f["end"] + 1])
        return False

    def same_values(self, file: str, a: dict, b: dict, idx) -> bool:
        """Two statements of one file sent with the same argument text (the SQL strings blanked): the same values, so
        the same row, whatever the two statements' texts say."""
        def args(st: dict) -> str | None:
            q = next((x for x in idx.by_file.get(file, []) if x.get("line") == st.get("line")), None)
            if not q or not st.get("line"):
                return None
            lines = self.lines(file)
            text = "\n".join(lines[int(st["line"]) - 1:int(q.get("end_line") or st["line"])])
            text = re.sub(r'"""[\s\S]*?"""|\'\'\'[\s\S]*?\'\'\'|`[^`]*`|"(?:[^"\\\n]|\\.)*"|\'(?:[^\'\\\n]|\\.)*\'', "\0", text)
            parts = text.split("\0", 1)
            rest = re.sub(r"\s+", "", parts[1]) if len(parts) == 2 else ""
            return rest if re.search(r"\w", rest) else None
        x, y = args(a), args(b)
        return bool(x) and x == y

    def serialised(self, q: dict, upto: int) -> bool:
        """A lock taken before line `upto`: in the function itself, or by every caller before it calls the function (a
        lease row FOR UPDATE, an advisory lock in the job that hands its transaction down). One request at a time."""
        return self.locked_before(q, upto) or self.held_by_callers(q)

    def _files(self, lang: str) -> list[str]:
        if lang not in self.by_lang:
            ext = {"python": (".py",), "go": (".go",), "typescript": (".ts", ".tsx", ".mts"), "javascript": (".js", ".mjs", ".cjs"),
                   "java": (".java",), "kotlin": (".kt",), "rust": (".rs",)}.get(lang, ())
            test = re.compile(r"(?:^|/)(?:tests?|__tests__|testdata|node_modules|vendor|\.git)/|_test\.go$|(?:^|/)test_[^/]*\.py$|\.(?:test|spec)\.[jt]sx?$")
            out = []
            for e in ext:
                for p in self.root.rglob(f"*{e}"):
                    rel = str(p.relative_to(self.root))
                    if p.is_file() and not test.search(rel):
                        out.append(rel)
            self.by_lang[lang] = sorted(out)
        return self.by_lang[lang]

    def held_by_callers(self, q: dict, depth: int = 3) -> bool:
        """Every call of the statement's function, found by its name in the repository's files of the language, comes
        after a lock its caller took (or the caller's callers, `depth` hops up). No caller found, or one without a lock:
        not held (a name shared with unrelated functions only keeps the finding)."""
        lang = q.get("language") or "python"
        lines = self.lines(q["file"])
        if q["file"] not in self.funcs:
            self.funcs[q["file"]] = shapes.functions(lines, lang)
        f = shapes.enclosing(self.funcs[q["file"]], int(q["line"]) - 1)
        if not f or not f.get("name") or depth <= 0:
            return False
        key = (q["file"], f["start"], depth)
        if key in self.caller_memo:
            return self.caller_memo[key]
        self.caller_memo[key] = False           # a cycle is not a lock
        head = lines[f["start"]] if f["start"] < len(lines) else ""
        method = (lang == "go" and re.match(r"\s*func\s*\(", head)) or (lang == "python" and re.match(r"\s*(?:async\s+)?def\s+\w+\s*\(\s*(?:self|cls)\b", head))
        # a method is called on a value (`.name(`); Go's unexported names are seen in their own package (directory) only
        call = re.compile(rf"{'[.]' if method else '(?<![\\w$])'}{re.escape(f['name'])}\s*\(")
        defn = re.compile(r"^\s*(?:async\s+)?(?:def|func|fn|function)\b")
        here = str(q["file"]).rsplit("/", 1)[0]
        callers = []
        for rel in self._files(lang):
            if lang == "go" and f["name"][:1].islower() and rel.rsplit("/", 1)[0] != here:
                continue
            for i, ln in enumerate(self.lines(rel)):
                if call.search(ln) and not defn.match(ln) and not (rel == q["file"] and f["start"] <= i <= f["end"]):
                    callers.append((rel, i + 1))
        ok = bool(callers) and all(self.locked_before({"file": rel, "line": ln, "language": lang}, ln, strict=True)
                                   or self.held_by_callers({"file": rel, "line": ln, "language": lang}, depth - 1) for rel, ln in callers)
        self.caller_memo[key] = ok
        return ok

    def from_read(self, r: dict, upto: int, slot: str, col: str) -> bool:
        """The slot text names the column `col` of the row the read was bound to (`row.col`, `row["col"]`) or the
        whole row, directly or through a variable last assigned from it before line `upto`."""
        lines = self.lines(r["file"])
        at = int(r["line"]) - 1
        var = next((m.group(1) for p in BOUND if at < len(lines) and (m := p.search(lines[at]))), None)
        if not var or var in ("err", "error", "_"):
            return False
        want = col.replace("_", "").lower()

        def names(text: str) -> bool:
            for m in re.finditer(rf"(?<![\w$.]){re.escape(var)}\b(\s*(?:\?\.|\.|\[\s*['\"])\s*([\w$]+))?", text):
                if not m.group(1) or m.group(2).replace("_", "").lower() == want:
                    return True
            return False
        if names(slot):
            return True
        for ident in set(re.findall(r"(?<![\w$.])([A-Za-z_$][\w$]*)", slot)) - {var}:
            last = None
            for ln in lines[at + 1:max(int(upto) - 1, at + 1)]:
                m = re.match(rf"\s*(?:const|let|var)?\s*{re.escape(ident)}\s*(?::[^=]+)?[-+*/]?=(?!=)(.*)", ln)
                if m:
                    last = m.group(1)
            if last is not None and names(last):
                return True
        return False


def _nearest_open(opens: list[dict], file: str) -> dict | None:
    same = [o for o in opens if o["file"] == file]
    if same:
        return same[0]
    d = file.rsplit("/", 1)[0]
    near = [o for o in opens if o["file"].startswith(d)]
    return near[0] if near else (opens[0] if len(opens) == 1 else None)


# --- foreign keys -------------------------------------------------------------------------------------------------------------

FK_INLINE = re.compile(r"^\s*\"?(\w+)\"?\s+[\w ()\[\]]+?\bREFERENCES\s+([\w.\"]+)\s*(?:\(\s*\"?(\w+)\"?\s*\))?([^,\n]*)", re.I | re.M)
FK_TABLE = re.compile(r"FOREIGN\s+KEY\s*\(([^)]*)\)\s*REFERENCES\s+([\w.\"]+)\s*(?:\(([^)]*)\))?([^,\n]*)", re.I)
CREATE = re.compile(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([\w.\"]+)\s*\(", re.I)
ALTER_FK = re.compile(r"ALTER\s+TABLE\s+(?:ONLY\s+)?(?:IF\s+EXISTS\s+)?([\w.\"]+)\s+ADD\s+(?:CONSTRAINT\s+\"?\w+\"?\s+)?FOREIGN\s+KEY\s*\(([^)]*)\)\s*"
                      r"REFERENCES\s+([\w.\"]+)\s*(?:\(([^)]*)\))?([^;]*)", re.I)
INDEX = re.compile(r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?(?:\"?\w+\"?\s+)?ON\s+(?:ONLY\s+)?([\w.\"]+)\s*"
                   r"(?:USING\s+\w+\s*)?\(([^)]*)\)", re.I)
PK = re.compile(r"PRIMARY\s+KEY\s*\(([^)]*)\)|UNIQUE\s*\(([^)]*)\)", re.I)


def _cols(text: str) -> list[str]:
    return [c.strip().strip('"').split()[0].lower() for c in (text or "").split(",") if c.strip()]


def schema_fks(root: Path, inventory: dict) -> tuple[list[dict], dict[str, list[list[str]]]]:
    """Foreign keys and index column lists from the repository's .sql files (migrations, schema dumps)."""
    fks: list[dict] = []
    idx: dict[str, list[list[str]]] = defaultdict(list)
    files = set()
    for t in (inventory or {}).get("tables") or []:
        for where in t.get("defined_at") or []:
            files.add(where.rsplit(":", 1)[0])
    for f in sorted(files):
        if not f.endswith(".sql"):
            continue
        try:
            text = (root / f).read_text(errors="replace")
        except OSError:
            continue
        text = re.sub(r"--[^\n]*", "", text)
        for m in CREATE.finditer(text):
            child = bare(m.group(1))
            depth, j = 1, m.end()
            while j < len(text) and depth:
                depth += {"(": 1, ")": -1}.get(text[j], 0)
                j += 1
            body = text[m.end():j - 1]
            for fm in FK_TABLE.finditer(body):
                fks.append({"child": child, "columns": _cols(fm.group(1)), "parent": bare(fm.group(2)), "parent_key": _cols(fm.group(3) or "id"),
                            "on_delete": _on_delete(fm.group(4)), "where": f"{f}:{text[:m.start()].count(chr(10)) + 1}"})
            for line in _top_level(body):
                fm = FK_INLINE.match(line)
                if fm and not re.match(r"\s*(?:CONSTRAINT|FOREIGN|PRIMARY|UNIQUE|CHECK)\b", line, re.I):
                    fks.append({"child": child, "columns": [fm.group(1).lower()], "parent": bare(fm.group(2)),
                                "parent_key": [(fm.group(3) or "id").lower()], "on_delete": _on_delete(fm.group(4)),
                                "where": f"{f}:{text[:m.start()].count(chr(10)) + 1}"})
                if re.search(r"\bPRIMARY\s+KEY\b|\bUNIQUE\b", line, re.I) and not re.match(r"\s*(?:CONSTRAINT|PRIMARY|UNIQUE)\b", line, re.I):
                    cm = re.match(r"\s*\"?(\w+)\"?", line)
                    if cm:
                        idx[child].append([cm.group(1).lower()])
            for pm in PK.finditer(body):
                idx[child].append(_cols(pm.group(1) or pm.group(2)))
        for m in ALTER_FK.finditer(text):
            fks.append({"child": bare(m.group(1)), "columns": _cols(m.group(2)), "parent": bare(m.group(3)), "parent_key": _cols(m.group(4) or "id"),
                        "on_delete": _on_delete(m.group(5)), "where": f"{f}:{text[:m.start()].count(chr(10)) + 1}"})
        for m in INDEX.finditer(text):
            idx[bare(m.group(1))].append(_cols(m.group(2)))
        for m in re.finditer(r"ALTER\s+TABLE\s+(?:ONLY\s+)?([\w.\"]+)\s+ADD\s+(?:CONSTRAINT\s+\"?\w+\"?\s+)?(?:PRIMARY\s+KEY|UNIQUE)\s*\(([^)]*)\)", text, re.I):
            idx[bare(m.group(1))].append(_cols(m.group(2)))
    return fks, idx


def _top_level(body: str) -> list[str]:
    """The items of a CREATE TABLE column list: split on commas outside parentheses."""
    out, depth, cur = [], 0, []
    for ch in body:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            out.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    out.append("".join(cur).strip())
    return [x for x in out if x]


def _on_delete(tail: str) -> str:
    m = re.search(r"ON\s+DELETE\s+(CASCADE|RESTRICT|NO\s+ACTION|SET\s+NULL|SET\s+DEFAULT)", tail or "", re.I)
    return re.sub(r"\s+", " ", m.group(1).upper()) if m else "NO ACTION"


def catalog_fks(catalog: dict | None) -> tuple[list[dict], dict[str, list[list[str]]], dict[str, dict]] | None:
    conns = [c for c in ((catalog or {}).get("connections") or {}).values() if c.get("engine") == "postgres"]
    if not conns:
        return None
    fks, idx, stats = [], defaultdict(list), {}
    for conn in conns:
        for t in conn.get("tables") or []:
            name = bare(t.get("name"))
            stats[name] = {"deleted": t.get("deleted"), "updated": t.get("updated"), "rows": t.get("rows")}
            for c in t.get("constraints") or []:
                if c.get("type") == "f":
                    m = re.match(r"FOREIGN KEY \(([^)]*)\) REFERENCES ([\w.\"]+)\(([^)]*)\)(.*)", c.get("definition") or "", re.I)
                    if m:
                        fks.append({"child": name, "columns": _cols(m.group(1)), "parent": bare(m.group(2)), "parent_key": _cols(m.group(3)),
                                    "on_delete": _on_delete(m.group(4)), "where": "catalog", "constraint": c.get("name")})
            for i in t.get("indexes") or []:
                m = re.search(r"\(([^)]*)\)", i.get("definition") or "")
                if m and i.get("is_valid", True) and " WHERE " not in (i.get("definition") or "").upper():
                    idx[name].append(_cols(m.group(1)))
    return fks, idx, stats


def fk_candidates(inventory: dict, root: Path, idx: Index, catalog: dict | None) -> list[dict]:
    got = catalog_fks(catalog)
    if got:
        fks, indexes, stats = got
        source = "catalog"
    else:
        fks, indexes = schema_fks(root, inventory)
        stats, source = {}, "repository"
    deletes: dict[str, list[dict]] = defaultdict(list)
    for q in idx.sites:
        if (q.get("engine") or "") not in ("postgres", "") or (q.get("statement") or "") not in ("delete", "update"):
            continue
        t = bare((q.get("writes") or q.get("tables") or [""])[0])
        if q.get("statement") == "delete":
            deletes[t].append(q)
    out = []
    seen = set()
    for fk in fks:
        cols = fk["columns"]
        if not cols or any(ix[:len(cols)] == cols for ix in indexes.get(fk["child"], [])):
            continue
        key = (fk["child"], tuple(cols))
        if key in seen:
            continue
        seen.add(key)
        dels = deletes.get(fk["parent"]) or []
        st = stats.get(fk["parent"]) or {}
        if not dels and not (st.get("deleted") or 0):
            continue
        q = dels[0] if dels else None
        where = q or _defined_at(inventory, fk)
        if where is None:
            continue
        out.append(candidate("fk_without_index", file=where["file"], line=where["line"], symbol=where.get("symbol") or "",
                             text=f"{fk['child']}.{','.join(cols)}->{fk['parent']}", engine="postgres",
                             why=f"deleting a {fk['parent']} row scans {fk['child']} ({', '.join(cols)} has no index)",
                             fk={"child": fk["child"], "column": cols[0], "columns": cols, "parent": fk["parent"], "parent_key": (fk["parent_key"] or ["id"])[0],
                                 "on_delete": fk["on_delete"], "source": source, "constraint": fk.get("constraint") or "",
                                 "parent_deletes": st.get("deleted"), "child_rows": (stats.get(fk["child"]) or {}).get("rows")},
                             delete_sql=(q or {}).get("sql"), tables=[fk["parent"], fk["child"]], origin_site=(q or {}).get("id"),
                             steps=[step_of(q)] if q else []))
    return out


def _where(sql: str) -> str:
    parts = re.split(r"\bWHERE\b", sql, flags=re.I)
    return parts[-1] if len(parts) > 1 else ""


def _defined_at(inventory: dict, fk: dict) -> dict | None:
    """Where the child table is defined in the repository (a foreign key the catalog lists, no delete site in the code)."""
    if fk.get("where") and fk["where"] != "catalog" and ":" in fk["where"]:
        f, line = fk["where"].rsplit(":", 1)
        return {"file": f, "line": int(line), "symbol": ""}
    for t in (inventory or {}).get("tables") or []:
        if bare(t.get("name")) == fk["child"] and t.get("defined_at") and not re.search(r"(?:^|/)tests?/|_tests?\.|test_", t["defined_at"][0]):
            f, _, line = t["defined_at"][0].rpartition(":")
            return {"file": f, "line": int(line or 1), "symbol": ""}
    return None


def load_catalog(out_dir: Path, settings: dict | None = None) -> dict | None:
    """db_catalog.json of the out dir (a pulled catalog), or the file `[kinds.transaction] catalog` names."""
    for p in ([Path(settings["catalog"])] if (settings or {}).get("catalog") else []) + [Path(out_dir) / "db_catalog.json"]:
        try:
            return json.loads(p.read_text())
        except (OSError, ValueError):
            continue
    return None
