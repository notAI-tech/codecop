"""act_without_claim: the one-row form of poll_then_mark. A handler or job reads one row (or document) by key, tests its
status against literals in the code (`if (c.status === "sent") refuse`), then acts (a send, a post, a charge) and
writes the status only after the act, with no claim in between: no conditional update that changes the status only
when it is still the one tested (`UPDATE .. WHERE id = :id AND status IN (..)`, `findOneAndUpdate` with the status in
its filter), no lock. A second request (a double click, a retried request, an overlapping scheduled run) that reads the
row while the first one is still acting sees the old status and acts again.

The rule (free) reads the source around the query call sites: the variable a one-row keyed read is assigned to (the
read's own line, or a call of the helper function that holds it), a test of that variable's status field against
literals, then in the function or in one function it hands the variable to: an outbound act and, after it, a write of
the status field. Not a site: a claim or a status write before the act, a lock taken first, test files.

The scenario: `claim_sessions` sessions act on the same item, the second `second_ms` after the first; the act lasts
`send_ms` (a stand-in: the real send time is an assumption the finding states). Each session runs the repository's
read, tests the status as the code does, acts, and writes the status. The fix claims first (one conditional update or
findAndModify) and acts only when it changed the row. Counted: items acted on more than once. MongoDB runs on the
engine's own sandbox, one mongosh session per CodeCop session.
"""

from __future__ import annotations

import copy
import json
import os
import queue
import re
import threading
import time
from pathlib import Path

from .bind import Unbound

FIELD = r"(?:status|state|\w+_status|\w+Status)"
LIT = r"(?:\"([^\"\n]{1,40})\"|'([^'\n]{1,40})'|([A-Z]\w*(?:\.[A-Z_]\w*)+))"
TEST = re.compile(rf"\b([A-Za-z_$][\w$]*)\s*(?:\?\.|\.)\s*({FIELD})\b\s*(===|!==|==|!=|\bnot\s+in\b|\bin\b)\s*[(\[]?\s*{LIT}")
SEQ = re.compile(rf"\s*[(\[]?\s*{LIT}(?:\s*,\s*{LIT})*")
WRITE = re.compile(rf"\b([A-Za-z_$][\w$]*)\s*\.\s*({FIELD})\s*=(?!=)\s*{LIT}")
REFUSES = re.compile(r"\b(?:throw|return|raise|continue|abort|badRequest|conflict|reject)\b|Error\(|\bnext\(\s*\w", re.I)
# an act whose repeat is the harm: a message sent, a post, a charge, a job queued
ACT = re.compile(r"(?<![\w$])(?:send|mail|e?mail_|notify|notif|publish|deliver|dispatch|enqueue|charge|payout|webhook|sms|transfer|"
                 r"push_?notif|trigger_?webhook)\w*\s*\(", re.I)
NOT_ACT = re.compile(r"\bres\.(?:send|status|json)\b|\.sendStatus\(|\bsendFile\(|\bsend_file\(|\.save\(|\bnext\(")
CLAIMED = re.compile(r"findOneAndUpdate|findAndModify|findByIdAndUpdate|updateOne|update_one|updateMany|\.update\(|select_for_update|"
                     r"\bFOR\s+(?:NO\s+KEY\s+)?UPDATE\b|\bUPDATE\b[^;]*\bWHERE\b|claim\w*\(|advisory_?lock|acquire_?lock|withLock", re.I)
ONE_OPS = {"findbyid", "findone", "findunique", "findfirst", "get", "first", "findbypk", "get_or_404", "findoneby", "findoneorfail",
           "findbyidorfail", "findfirstorthrow", "finduniqueorthrow", "first_or_404"}
SKIP_DIRS = {"node_modules", ".git", "dist", "build", "vendor", "venv", ".venv", "__pycache__", "coverage", ".next", "out", "public", "static"}
TEST_PATH = re.compile(r"(?:^|/)(?:tests?|__tests__|spec|e2e)/|\.(?:test|spec)\.|(?:^|/)test_\w+\.py$|_test\.py$")
EXT = {".js": "javascript", ".mjs": "javascript", ".cjs": "javascript", ".ts": "typescript", ".py": "python"}


def _keyed_one_row(q: dict) -> str | None:
    """The key column (`_id` on MongoDB) of a read that returns one row by key, else None."""
    if (q.get("statement") or "") != "select":
        return None
    sql = q.get("sql") or ""
    op = str((q.get("orm") or {}).get("operation") or "").lower()
    if (q.get("engine") or "") == "mongodb":
        try:
            cmd = json.loads(sql)
        except ValueError:
            return None
        if not isinstance(cmd, dict) or not isinstance(cmd.get("find"), str):
            return None
        flt = cmd.get("filter") if isinstance(cmd.get("filter"), dict) else {}
        slots = [k for k, v in flt.items() if isinstance(v, str) and v.startswith("«") and not k.startswith("«")]
        if not slots or not (cmd.get("limit") == 1 or op in ONE_OPS):
            return None
        return "_id" if "_id" in slots else slots[0]
    from .rules import KEYED, lock_of
    m = KEYED.search(sql) or re.search(r"\bWHERE\b[^;]*?\b(\w+)\"?\s*=\s*(«[^»]*»)", sql, re.I | re.S)
    if not m or lock_of(sql) or re.search(r"^\s*SELECT\s+(?:count|sum|max|min|avg)\s*\(", sql, re.I):
        return None
    if op in ONE_OPS or re.search(r"\bLIMIT\s+1\b", sql, re.I) or re.fullmatch(r"\w*id", m.group(1), re.I):
        return m.group(1)
    return None


def _files(root: Path):
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x not in SKIP_DIRS and not x.startswith(".")]
        for f in files:
            lang = EXT.get(os.path.splitext(f)[1])
            if not lang:
                continue
            p = Path(d) / f
            rel = str(p.relative_to(root))
            if TEST_PATH.search(rel):
                continue
            try:
                if p.stat().st_size > 1_000_000:
                    continue
                yield rel, lang, p.read_text(errors="replace")
            except OSError:
                continue


def _literals(text: str) -> list[str]:
    """The literals a test compares with: the one after the operator, or the list of them (`in ("a", "b")`)."""
    m = SEQ.match(text)
    text = m.group(0) if m else ""
    return [a or b or c for a, b, c in re.findall(LIT, text)]


def candidates(idx, inventory: dict, root, make, counts: dict) -> list[dict]:
    """Rule candidates (`idx` is rules.Index, `make` rules.candidate)."""
    from . import shapes
    from .rules import step_of
    reads: dict[str, list[dict]] = {}
    at_line: dict[tuple[str, int], dict] = {}
    for q in idx.sites:
        key = _keyed_one_row(q)
        if not key:
            continue
        q = {**q, "_key": key}
        at_line[(q["file"], int(q.get("line") or 0))] = q
        tail = str(q.get("symbol") or "").split(".")[-1]
        if tail:
            reads.setdefault(tail, []).append(q)
    if not reads and not at_line:
        return []
    # status writes the code sends as SQL (`UPDATE t SET status = 'sent' WHERE id = ..`): (file, line) -> (table, SET text)
    updates = {(q["file"], int(q.get("line") or 0)): (str((q.get("writes") or q.get("tables") or [""])[0]).split(".")[-1].lower(),
                                                      (re.search(r"\bSET\b(.*?)(?:\bWHERE\b|$)", q.get("sql") or "", re.I | re.S) or [None, ""])[1])
               for q in idx.sites if (q.get("statement") or "") == "update"}
    out: list[dict] = []
    for rel, lang, text in _files(Path(root)):
        if not TEST.search(text):
            continue
        lines = text.splitlines()
        funcs = shapes.functions(lines, lang)
        done: set = set()
        for i, ln in enumerate(lines):
            m = TEST.search(ln)
            if not m:
                continue
            var, field = m.group(1), m.group(2)
            fn = shapes.enclosing(funcs, i)
            if not fn or (fn["name"], var, field) in done:
                continue
            done.add((fn["name"], var, field))
            r, read_line = _read_of(var, lines, fn["start"], i, rel, at_line, reads)
            if r is None:
                counts["claim_status_test_no_keyed_read"] = counts.get("claim_status_test_no_keyed_read", 0) + 1
                continue
            tests = [j for j in range(read_line, min(fn["end"], i + 12) + 1)
                     if (t := TEST.search(lines[j])) and t.group(1) == var and t.group(2) == field]
            tested = list(dict.fromkeys(v for j in tests for v in _literals(lines[j][TEST.search(lines[j]).end(3):])))
            refuses = any(REFUSES.search(lines[j] + " " + (lines[j + 1] if j + 1 < len(lines) else "")) for j in tests)
            ops = {TEST.search(lines[j]).group(3).strip() for j in tests}
            path = _path(lines, funcs, fn, tests[-1] + 1, var, lang, loop_end(lines, fn, i, lang))
            act = write = claimed = None
            for j in path:
                t = lines[j]
                if shapes.COMMENT.get(lang, shapes.COMMENT["default"]).match(t):
                    continue
                w = WRITE.search(t)
                if w and w.group(2) == field:
                    write = (j, w.group(3) or w.group(4) or w.group(5))
                    break
                u = updates.get((rel, j + 1))
                if u and u[0] == str((r.get("tables") or [""])[0]).split(".")[-1].lower() and re.search(rf"\b{field}\b", u[1]):
                    lit = re.search(rf"\b{field}\"?\s*=\s*'([^']*)'", u[1])
                    write = (j, lit.group(1) if lit else "done")
                    break
                if act is None and CLAIMED.search(t) and (field in t or "claim" in t.lower() or "update" in t.lower()):
                    claimed = j
                    break
                if act is None and (ACT.search(t) or any(p.search(t) for _, p in shapes.CALLS)) and not NOT_ACT.search(t):
                    act = j
            if claimed is not None:
                counts["already_safe.claim_before_act"] = counts.get("already_safe.claim_before_act", 0) + 1
                continue
            if write is None or act is None:
                counts["claim_no_act_then_status_write"] = counts.get("claim_no_act_then_status_write", 0) + 1
                continue
            if not tested or write[1] is None:
                continue
            if any(re.search(r"idempoten", lines[j], re.I) for j in path[:path.index(write[0]) + 1]):
                # the act carries an idempotency key: the provider answers a repeat with the first result
                counts["already_safe.claim_idempotent_act"] = counts.get("already_safe.claim_idempotent_act", 0) + 1
                continue
            # what lets the request go on: not one of the refused values, or one of the allowed ones
            negative = any(o in ("!==", "!=", "not in") for o in ops)
            allowed = tested if (negative == refuses) else []
            refused = [] if allowed else tested
            if allowed and write[1] in allowed:
                continue
            T = (r.get("tables") or [""])[0]
            out.append(make("act_without_claim", file=rel, line=i + 1, symbol=fn["name"], text=f"{T}.{field}:{rel}:{fn['name']}",
                            engine=r.get("engine") or "", site=None,
                            why=f"reads one {T} row, tests {field} ({', '.join(tested[:4])}), acts at line {act + 1} and sets {field} = "
                                f"{write[1]} only after (line {write[0] + 1}); nothing claims the row first",
                            read_sql=r.get("sql"), read_site=r.get("id"), key=r["_key"], field=field, refused=refused, allowed=allowed,
                            written=write[1], act_line=act + 1, act_text=_act_name(lines[act], lang), write_line=write[0] + 1,
                            tables=[T], origin_site=r.get("id"),
                            steps=[step_of(r), {"line": i + 1, "op": "other", "what": "status tested"},
                                   {"line": act + 1, "op": "call", "what": "act"}, {"line": write[0] + 1, "op": "update", "table": T}]))
    return out


def _act_name(line: str, lang: str) -> str:
    """The act's call as written (`emailService.sendNewsletterCampaign`)."""
    from . import shapes
    m = ACT.search(line)
    if m:
        head = re.search(r"[\w$.]*$", line[:m.start()]).group(0)
        return (head + m.group(0)).rstrip("( ")[:80]
    return next((w for w, p in shapes.CALLS if p.search(line)), "a call")


def _read_of(var: str, lines: list[str], start: int, upto: int, rel: str, at_line: dict, reads: dict) -> tuple[dict | None, int]:
    """The one-row keyed read `var` was last assigned from before line `upto` (0-based) in the function: a read call
    site on the assignment's line, or a call of the function that holds one (its name unique among such reads)."""
    pat = re.compile(rf"^\s*(?:(?:const|let|var)\s+)?{re.escape(var)}\s*(?::[^=]+)?=(?!=)\s*(.*)$")
    for j in range(upto - 1, start - 1, -1):
        m = pat.match(lines[j])
        if not m:
            continue
        got = at_line.get((rel, j + 1))
        if got:
            return got, j
        text = "\n".join(lines)
        for name in re.findall(r"([A-Za-z_$][\w$]*)\s*\(", m.group(1)):
            hits = reads.get(name) or []
            if len({h["file"] for h in hits}) == 1 and len({h["_key"] for h in hits}) == 1 and _imports(rel, text, hits[0]["file"]):
                return hits[0], j
        return None, j
    return None, start


def _imports(rel: str, text: str, other: str) -> bool:
    """The helper's file is this file or one it names in an import (its module name: `campaign.repository`, `db`)."""
    if rel == other:
        return True
    stem = os.path.splitext(os.path.basename(other))[0]
    if stem in ("index", "__init__"):
        stem = os.path.basename(os.path.dirname(other))
    return bool(stem) and bool(re.search(rf"^\s*(?:import|from|const|let|var|export)\b[^\n]*[\s/.'\"]{re.escape(stem)}(?:\.(?:js|ts|mjs|cjs))?['\"\s;,)]", text, re.M)
                               or re.search(rf"require\(\s*['\"][^'\"]*\b{re.escape(stem)}(?:\.js)?['\"]", text))


PY_LOOP = re.compile(r"^\s*(?:async\s+)?(?:for|while)\b")
BRACE_LOOP = re.compile(r"^\s*(?:for|while)\b|\.(?:forEach|map|each)\(")


def loop_end(lines: list[str], fn: dict, i: int, lang: str) -> int:
    """The last line of the innermost loop of the function that holds line `i`, else the function's last line: what one
    turn of that loop reaches (a status tested in one loop is acted on and set in that loop, not in the next one)."""
    if lang == "python":
        ind = lambda t: len(t) - len(t.lstrip())  # noqa: E731
        cur = ind(lines[i])
        for j in range(i - 1, fn["start"] - 1, -1):
            t = lines[j]
            if not t.strip() or ind(t) >= cur:
                continue
            cur = ind(t)
            if PY_LOOP.match(t):
                end = j
                for k in range(j + 1, fn["end"] + 1):
                    if lines[k].strip() and ind(lines[k]) <= cur:
                        break
                    end = k
                return end
        return fn["end"]
    for j in range(i - 1, fn["start"] - 1, -1):
        if BRACE_LOOP.search(lines[j]):
            depth, opened = 0, False
            for k in range(j, fn["end"] + 1):
                depth += lines[k].count("{") - lines[k].count("}")
                opened = opened or "{" in lines[k]
                if opened and depth <= 0:
                    if k >= i:
                        return k
                    break
    return fn["end"]


def _path(lines: list[str], funcs: list[dict], fn: dict, frm: int, var: str, lang: str, upto: int | None = None) -> list[int]:
    """The lines after the test in order: the function's own (to `upto`), with the body of one function of the file it
    hands `var` to spliced in at its call."""
    by_name = {f["name"]: f for f in funcs}
    out: list[int] = []
    used = False
    for j in range(frm, min(fn["end"], fn["end"] if upto is None else upto) + 1):
        for name in [] if used else re.findall(r"([A-Za-z_$][\w$]*)\s*\(([^)]*)\)", lines[j]):
            g = by_name.get(name[0])
            if g and g is not fn and re.search(rf"(?<![\w$.]){re.escape(var)}\b", name[1]):
                out.extend(range(g["start"] + 1, g["end"] + 1))      # the callee's body first, then the line calling it
                used = True
                break
        out.append(j)
    return out


# --- the scenario's facts (plan.py) -------------------------------------------------------------------------------------

def facts(cand: dict, inventory: dict, catalog: dict | None, engine: str, settings: dict) -> dict:
    base = {"field": cand["field"], "refused": cand.get("refused") or [], "allowed": cand.get("allowed") or [],
            "written": cand.get("written") or "done", "items": int(settings.get("claim_rounds") or 10),
            "sessions": int(settings.get("claim_sessions") or 2), "send_ms": float(settings.get("send_ms") or 200),
            "second_ms": float(settings.get("second_ms") if settings.get("second_ms") is not None else 100)}
    base["in_progress"] = next((v for v in base["refused"] if v != base["written"]), "claimed" if "sending" in base["allowed"] else "sending")
    base["initial"] = base["allowed"][0] if base["allowed"] else "codecop_ready"
    if engine == "mongodb":
        return {**base, **_mongo(cand)}
    return {**base, **_sql(cand, inventory, catalog, engine, base)}


def _mongo(cand: dict) -> dict:
    cmd = json.loads(cand.get("read_sql") or "{}")
    T, key = cmd.get("find"), cand.get("key") or "_id"
    slots = [k for k, v in (cmd.get("filter") if isinstance(cmd.get("filter"), dict) else {}).items() if isinstance(v, str) and v.startswith("«")]
    if not T or slots != [key]:
        raise Unbound("the read's filter has run-time values other than the key")
    shown = cmd["filter"][key]
    cmd["filter"][key] = "«codecop:k»"
    return {"_extracted": True, "table": T, "key": key, "read": json.dumps(cmd, ensure_ascii=False), "key_text": shown}


def _sql(cand: dict, inventory: dict, catalog: dict | None, engine: str, base: dict) -> dict:
    from .bind import analyze, named, quote
    from .check_insert import values_named
    from .plan import Seeder, _param_values, _seed_table
    rsql, _ = named(values_named(cand.get("read_sql") or "", {}))
    r = analyze(rsql, engine)
    T = r["main"]
    kp = next((n for n, p in r["params"].items() if (p.get("column") or "").lower() == (cand.get("key") or "").lower()), None)
    if not T or not kp:
        raise Unbound("the read's key placeholder was not found")
    seeder = Seeder(inventory, catalog, engine)
    key, field = seeder.col(T, cand["key"])["name"], seeder.col(T, base["field"])["name"]
    if seeder.col(T, field)["family"] not in ("text", ""):
        raise Unbound(f"{T}.{field} is not text")
    others = _param_values(r, seeder, {kp}, 1)
    setup = seeder.setup([T]) + [_seed_table(seeder, T, base["items"], [r], unique={key.lower()}),
                                 f"UPDATE {quote(T)} SET \"{field}\" = '{base['initial']}'"]
    read = rsql.replace(f":{kp}", ":k")
    star = re.search(r"^\s*SELECT\s+(?:[\w\".]+\.)?\*", rsql, re.I)
    if not star and not any((c.get("column") or "").lower() == field.lower() for c in r["select_columns"]):
        raise Unbound(f"the read does not return {field}")
    return {"_extracted": True, "table": T, "key": key, "params": others,
            "read": f'SELECT "{field}" FROM ({read}) q', "keys_sql": f'SELECT "{key}" FROM {quote(T)} ORDER BY 1 LIMIT {base["items"]}',
            "setup": setup}


# --- the scenario (scenarios.py) ------------------------------------------------------------------------------------------

def _lit(v: str) -> str:
    return "'" + str(v).replace("'", "''") + "'"


def build_scenario(f: dict):
    from .bind import quote
    from .scenarios import Scenario, series
    from .schedule import Program
    engine = f.get("engine") or "postgres"
    field, written, prog = f.get("field") or "status", f.get("written") or "sent", f.get("in_progress") or "sending"
    refused = f.get("refused") or ([] if f.get("allowed") else [written, prog])
    allowed = f.get("allowed") or []
    initial = f.get("initial") or "codecop_ready"
    taken = list(dict.fromkeys(refused + [prog]))      # the claim refuses a row another request holds, too
    items, n = int(f.get("items") or 10), int(f.get("sessions") or 2)
    send, second = float(f.get("send_ms") or 200), float(f.get("second_ms") if f.get("second_ms") is not None else 100)
    period = (send * 2 + second * n + 100) / 1000.0
    T = f.get("table") or "codecop_campaigns"
    key = f.get("key") or ("_id" if engine == "mongodb" else "id")
    params = dict(f.get("params") or {})
    if engine == "mongodb":
        guard = {"$in": allowed} if allowed else {"$nin": taken}
        setup = [json.dumps({"drop": T}, ensure_ascii=False),
                 json.dumps({"insert": T, "documents": [{"_id": k, field: initial} for k in range(1, items + 1)]}, ensure_ascii=False)]
        read = f.get("read") or json.dumps({"find": T, "filter": {key: "«codecop:k»"}, "limit": 1}, ensure_ascii=False)
        mark = json.dumps({"update": T, "updates": [{"q": {key: "«codecop:k»"}, "u": {"$set": {field: written}}}]}, ensure_ascii=False)
        claim = json.dumps({"findAndModify": T, "query": {key: "«codecop:k»", field: guard}, "update": {"$set": {field: prog}}, "new": True}, ensure_ascii=False)
        count = json.dumps({"count": T, "query": {field: written}}, ensure_ascii=False)
        shown = json.dumps(f.get("key_text") or "«id»", ensure_ascii=False)
        fix_before = (f"{read}\n// {field} tested in the code; then the act (a send); then\n{mark}").replace('"«codecop:k»"', shown)
        fix_after = (f"{claim}\n// act only when it returned the document; then\n{mark}").replace('"«codecop:k»"', shown)
    else:
        q = quote(T)
        cond = f"\"{field}\" IN ({', '.join(map(_lit, allowed))})" if allowed else \
            f"(\"{field}\" IS NULL OR \"{field}\" NOT IN ({', '.join(map(_lit, taken))}))"
        setup = f.get("setup") or [f"CREATE TABLE {q} (\"{key}\" bigint PRIMARY KEY, \"{field}\" text)",
                                   f"INSERT INTO {q} (\"{key}\", \"{field}\") SELECT x, {_lit(initial)} FROM {series(engine, items)}"]
        read = f.get("read") or f"SELECT \"{field}\" FROM {q} WHERE \"{key}\" = :k"
        mark = f"UPDATE {q} SET \"{field}\" = {_lit(written)} WHERE \"{key}\" = :k"
        claim = f"UPDATE {q} SET \"{field}\" = {_lit(prog)} WHERE \"{key}\" = :k AND {cond}"
        count = f"SELECT count(*) FROM {q} WHERE \"{field}\" = {_lit(written)}"
        fix_before = f"{read}\n-- {field} tested in the code; then the act (a send); then\n{mark}"
        fix_after = f"{claim}  -- act only when it changed a row; then\n{mark}"

    def goes_on(rows) -> bool:
        if not rows:
            return False
        row = rows[0]
        v = row.get(field) if isinstance(row, dict) else row[0]
        return v in allowed if allowed else v not in refused

    def program(claim_first: bool) -> Program:
        def step(s, i, k):
            if k >= items:
                return False
            from .scenarios import session_keys
            ks = session_keys(s, f, list(range(1, items + 1)))
            if k >= len(ks):
                return False
            wait = s.t0 + k * period + i * second / 1000.0 - time.perf_counter()
            if wait > 0:
                time.sleep(wait)
            item = ks[k]
            if claim_first:
                s.q(claim, {**params, "k": item})
                if s.rowcount != 1:
                    return True                       # refused: someone else holds it
            elif not goes_on(s.q(read, {**params, "k": item})):
                return True
            s.call(send, act=item)
            s.q(mark, {**params, "k": item})
            return True

        def check(c, sessions):
            marked = int(c.run(count)[0][0] or 0)
            acts = [a for s in sessions for a in s.acts]
            dups = len(acts) - len(set(acts))
            return ({"acts": len(acts), "duplicates": dups, "marked": marked, "items": items},
                    (marked, len(set(acts))), dups == 0 and len(set(acts)) == items and marked == items)
        return Program(setup=setup, step=step, check=check)

    return Scenario("act_without_claim", engine, {"before": program(False), "after": program(True)},
                    invariant="every item acted on exactly once, and its status set", statements="extracted" if f.get("_extracted") else "modelled",
                    sessions=n, operations=items, think_ms=send, items=items, of=items,
                    fix={"change": "claim_first", "before": fix_before, "after": fix_after},
                    tradeoff="An item claimed and then failed stays claimed: the act needs a way back (a failed status, "
                             "a retry) instead of being repeated by the next request.",
                    compared="items acted on, items whose status was set, acts per item")


# --- MongoDB: one mongosh session per CodeCop session -------------------------------------------------------------------

class MongoDb:
    """The schedule's database interface over the MongoDB sandbox (engines/mongodb.py): a statement is a command as
    JSON text, `«codecop:name»` in it bound from the parameters. Sessions are kept open between runs."""

    engine = "mongodb"

    def __init__(self, sandbox):
        self.sb = sandbox
        self.version = getattr(sandbox, "version", "")
        if not hasattr(sandbox, "_codecop_pool"):
            sandbox._codecop_pool = queue.Queue()
            sandbox._codecop_all = []

    def reset(self, setup: list[str]) -> None:
        from ...engines.base import QueryError
        for cmd in setup:
            try:
                self.sb.command(json.loads(cmd))
            except QueryError as e:
                if "drop" not in cmd[:10]:
                    raise
                _ = e                               # dropping a collection that is not there

    def connect(self) -> "MongoConn":
        try:
            s = self.sb._codecop_pool.get_nowait()
        except queue.Empty:
            s = copy.copy(self.sb)                  # its own mongosh process, the same container
            s._proc, s._out, s._lock = None, queue.Queue(), threading.Lock()
            self.sb._codecop_all.append(s)
        return MongoConn(self, s)

    def close(self) -> None:
        pass


def close_sessions(sandbox) -> None:
    for s in getattr(sandbox, "_codecop_all", []):
        s._session_close()


class MongoConn:
    def __init__(self, db: MongoDb, s):
        self.db, self.s, self.rowcount = db, s, 0

    def run(self, sql: str, params: dict | None = None) -> list:
        from ...engines.base import QueryError
        from .schedule import DbError
        text = sql
        for k, v in (params or {}).items():
            text = text.replace(json.dumps(f"«codecop:{k}»", ensure_ascii=False), json.dumps(v))
        try:
            res = self.s.command(json.loads(text))
        except QueryError as e:
            raise DbError("other", str(e)[:200]) from None
        if "cursor" in res:
            rows = (res.get("cursor") or {}).get("firstBatch") or []
            self.rowcount = len(rows)
            return rows
        if "value" in res:
            self.rowcount = 1 if res.get("value") else 0
            return [res["value"]] if res.get("value") else []
        if '"count"' in text[:12]:
            self.rowcount = 1
            return [(int(res.get("n") or 0),)]
        self.rowcount = int(res.get("nModified", res.get("n")) or 0)
        return []

    def begin(self, mode: str = "") -> None:
        pass

    def commit(self) -> None:
        pass

    def rollback(self) -> None:
        pass

    def close(self) -> None:
        self.db.sb._codecop_pool.put(self.s)


def mongo_sandbox(cfg: dict, log=None):
    from ...engines.mongodb import MongoSandbox
    sb = MongoSandbox(str(cfg.get("mongo_version") or "8.0"))
    if log:
        log(f"transaction: starting a MongoDB {sb.version} sandbox")
    sb.start()
    return sb
