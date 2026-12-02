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
- sqlite_no_wal_timeout: a SQLite database opened without WAL or without a busy timeout, in a repository that writes it.

Each candidate keeps the facts the planner binds (statements in order, tables) and the reason it was chosen; what the
rules cannot classify is marked `ask`.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from pathlib import Path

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

def classify(sites: list[dict], inventory: dict, root: Path, catalog: dict | None = None, settings: dict | None = None) -> tuple[list[dict], dict]:
    """(candidates, counts): every rule over the kind's discovered sites and the query call sites."""
    idx = Index(inventory)
    blocks = [s for s in sites if s.get("shape") == "tx" and not s.get("is_test")]
    opens = [s for s in sites if s.get("shape") == "sqlite_open" and not s.get("is_test")]
    rmws = [s for s in sites if s.get("shape") == "orm_rmw" and not s.get("is_test")]
    counts: dict = defaultdict(int)
    out: list[dict] = []
    seen: set = set()

    def add(c: dict) -> None:
        key = (c["scenario"], c["file"], c["line"])
        if key in seen:
            return
        seen.add(key)
        if ONE_OFF.search("/" + c["file"]) and not (c["scenario"] == "fk_without_index" and not c.get("delete_sql")):
            counts["skipped.migrations_scripts_examples"] += 1        # run once, alone, by hand: nobody runs them concurrently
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
                if (r.get("statement") or "") != "select" or lock_of(r.get("sql") or "") or not KEYED.search(r.get("sql") or ""):
                    continue
                t = bare((r.get("tables") or [""])[0])
                for w in group:
                    if (w.get("line") or 0) <= (r.get("line") or 0) or (w.get("statement") or "") != "update" or bare((w.get("writes") or [""])[0]) != t:
                        continue
                    sm = SET_PARAM.search(w.get("sql") or "")
                    if not sm:
                        continue
                    cols = re.findall(r"\b(\w+)\s*=\s*(?:\$\d+|\?|%s|:\w+|@\w+|%\(\w+\)s)", sm.group(1))
                    read_cols = re.split(r"\bFROM\b", r.get("sql") or "", flags=re.I)[0]
                    hit = [c for c in cols if re.search(rf"\b{re.escape(c)}\b", read_cols)]
                    if not hit or not KEYED.search(w.get("sql") or ""):
                        continue
                    b = block_of_line.get((file, r["line"]))
                    if b and (b.get("isolation") or "").startswith(("SERIALIZABLE", "REPEATABLE")):
                        counts["already_safe.rmw_serializable"] += 1
                        continue
                    add(candidate("read_modify_write", file=file, line=r["line"], symbol=fn, text=(r.get("sql") or "") + (w.get("sql") or ""),
                                  engine=r.get("engine") or "", why=f"reads {t}.{hit[0]} and writes it back from the application",
                                  read_sql=r.get("sql"), write_sql=w.get("sql"), column=hit[0], tables=[t], origin_site=r.get("id"),
                                  ask=not COUNTER.search(hit[0]),
                                  steps=[step_of(r), {"line": None, "op": "other", "what": "compute"}, step_of(w)]))
                    break
    for s in rmws:
        add(candidate("read_modify_write", file=s["file"], line=s["line"], symbol=s.get("symbol") or "", text=f"{s.get('model')}.{s.get('field')}",
                      engine="", why=f"reads a {s.get('model')}, changes {s.get('field')} from its own value and saves it, unlocked",
                      site=s, tables=[bare(s.get("model") or "")], column=s.get("field"), orm=True,
                      steps=[{"line": s["line"], "op": "select", "table": bare(s.get("model") or "")},
                             {"line": s.get("inc_line"), "op": "other", "what": "compute"},
                             {"line": s.get("end_line"), "op": "update", "table": bare(s.get("model") or "")}]))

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
        for i in range(len(ups)):
            for j in range(i + 1, len(ups)):
                ki, kj = KEYED.search(ups[i]["sql"]), KEYED.search(ups[j]["sql"])
                # two direct updates of one table, on its key, one after the other (not two arms of a switch through a callee)
                if ups[i]["table"] == ups[j]["table"] and not ups[i].get("via") and not ups[j].get("via") and ki and kj \
                        and ki.group(1) == kj.group(1) and ups[i]["line"] != ups[j]["line"] and eng in ("postgres", ""):
                    add(candidate("lock_order", file=b["file"], line=b["line"], symbol=b.get("symbol") or "", text=f"self:{ups[i]['sql']}",
                                  engine=eng, why=f"updates two rows of {ups[i]['table']} in the order the caller gives them",
                                  site=b, update_sql=ups[i]["sql"], tables=[ups[i]["table"]], ask=True, steps=_with_calls(steps, calls)))
        if eng == "sqlite" and b.get("begin_mode") not in ("IMMEDIATE", "EXCLUSIVE"):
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
    for c in row_order_candidates(idx.sites, candidate):
        add(c)
    # SQLite opened without WAL or a busy timeout, when the repository writes SQLite
    sqlite_writes = [q for q in idx.sites if (q.get("engine") or "") == "sqlite" and (q.get("statement") or "") in ("insert", "update", "delete")]
    for o in opens:
        counts["sqlite_opens"] += 1
        if re.search(r"mode=ro\b|read_?only|SQLITE_OPEN_READONLY|immutable=1", o.get("text") or "", re.I):
            counts["sqlite_opens_read_only"] += 1
            continue
        if o.get("wal") and (o.get("busy_timeout_ms") or 0) > 0:
            counts["already_safe.sqlite_wal_and_timeout"] += 1
            continue
        if not sqlite_writes:
            continue
        add(candidate("sqlite_no_wal_timeout", file=o["file"], line=o["line"], symbol=o.get("symbol") or "", text=o.get("text") or "",
                      engine="sqlite", why=("opened without WAL" if not o.get("wal") else "WAL")
                      + (" and without a busy timeout" if not o.get("busy_timeout_ms") else f", busy timeout {o['busy_timeout_ms']} ms"),
                      site=o, wal=o.get("wal"), busy_timeout_ms=o.get("busy_timeout_ms"), tables=[], steps=[],
                      # the settings are facts; whether two connections or processes write this file at once is not
                      ask=True))
    return out, dict(counts)


def _with_calls(steps: list[dict], calls: list[dict]) -> list[dict]:
    out = [dict(st) for st in steps] + [{"line": c["line"], "op": "call", "what": c["what"], "via": c.get("via")} for c in calls]
    out.sort(key=lambda st: st.get("line_in_block") or st.get("line") or 0)
    return out[:24]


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
