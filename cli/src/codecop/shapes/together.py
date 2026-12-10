"""Several reads of one table with one filter on one code path (shapes/__init__.py has the outcome words).

Two or more statements read the same table with the same filter and the same values and differ only in what they select:
another column of the same row (`SELECT a ... WHERE key = ?`, then `SELECT b ... WHERE key = ?`), or another count over
the same rows (`count(*) ... AND x`, `count(*) FILTER (WHERE y)`). Each is a round trip; one statement returns them all.

A path is one function, or one function and the functions it calls directly (one hop; the call's line orders them), so
a middleware that reads a profile, then calls a helper that reads it again, is one path. Values are the same when the
argument texts are, after a callee's parameters are put back to the call's arguments and one assignment in the calling
function (`res.locals.userId = user.id`).

Not a group: different tables or filters; SQLite (an in-process read has no round trip); one statement (subqueries of one
statement are one round trip). A write to the table between the reads (an INSERT or DELETE, an UPDATE of a column a later
read selects, or a call to a function that writes it) splits the group there; the whole group is then listed as not
judged with that write named.

Proof (PostgreSQL): the statements as written, one after another, against the merged one (`SELECT a, b, c ... WHERE key =
v`; `count(*) FILTER (WHERE <what differs>)` per count), on the most common value of each filter column; the same values,
compared per original statement; round trips N -> 1, pages and server time. The sandbox is on the loopback, so the time
saved is a lower bound for a networked database and far below an HTTP round trip to a hosted API. Fixed only on a path
that runs on every request (one function reached from many routes at hop 0: middleware), in a per-item loop or from a
scheduled job; anywhere else it is a "Low value fix".
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from . import done
from .common import bare, columns_of, definitions, find_top, split_list, split_select, spelled

SLOT = re.compile(r"«([^»]*)»|(\$\d+)|(%\(\w+\)s|%s)|(?<![\w:])(:\w+)\b|(\?)|\{(\w+)\s*:[^{}]+\}")
COUNT = re.compile(r"^\s*count\s*\(\s*(?:\*|1)\s*\)\s*(?:FILTER\s*\(\s*WHERE\s+(?P<f>.+)\)\s*)?(?:AS\s+[\w\"`]+\s*)?$", re.I | re.S)
FN_DEF = re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:function\s*\*?\s*(?P<a>\w+)\s*(?:<[^()]*>)?\s*\(|def\s+(?P<b>\w+)\s*\(|"
                    r"func\s+(?:\([^)]*\)\s*)?(?P<c>\w+)\s*\(|(?:const|let|var)\s+(?P<d>\w+)\s*=\s*(?:async\s+)?(?:function\b|\([^)]*\)\s*=>|\w+\s*=>)|"
                    r"(?:(?:public|private|protected|static|async|override)\s+)*(?P<e>\w+)\s*\([^)]*\)\s*(?::\s*[\w<>\[\]|, .]+)?\s*\{\s*$)")
NOT_FN = {"if", "for", "while", "switch", "catch", "return", "function", "else", "do", "try", "with"}


def short(symbol: str) -> str:
    return str(symbol or "").split(".")[-1]


# --------------------------------------------------------------------------- reading one statement

def _strip(text: str, table: str, alias: str) -> str:
    """Qualifiers of the table and its alias taken off (`"public"."t"."c"`, `t.c`, `m.c` -> c)."""
    out = re.sub(r'(?:"?\w+"?\.)?"?' + re.escape(table) + r'"?\.(?=["\w])', "", text, flags=re.I)
    if alias:
        out = re.sub(r'(?<![\w."])"?' + re.escape(alias) + r'"?\.(?=["\w])', "", out)
    return out


def _conjuncts(where: str) -> list[str]:
    """Top-level AND parts of a WHERE (one part when it has a BETWEEN or an OR at the top)."""
    w = where.strip()
    if re.search(r"\bBETWEEN\b", w, re.I) or find_top(w, "OR") >= 0:
        return [w]
    parts, start, i = [], 0, 0
    while True:
        j = find_top(w, "AND", i)
        if j < 0:
            break
        parts.append(w[start:j].strip())
        start = i = j + 3
    parts.append(w[start:].strip())
    return [p for p in parts if p]


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", SLOT.sub("?", text).replace('"', "").replace("`", "")).strip().lower()


def _slots(text: str) -> list[str]:
    return [next(g for g in m.groups() if g is not None) for m in SLOT.finditer(text)]


def read_of(sql: str) -> dict | None:
    """{table, alias, kind: columns | count, cols, filt (a count's FILTER), conj: [{text, norm, slots}], tail} of a plain
    one-table SELECT, else None."""
    p = split_select(sql or "")
    if p is None or p["grouped"] or p["distinct"] or p.get("offset"):
        return None
    m = re.match(r'^FROM\s+((?:"?\w+"?\.)?"?(\w+)"?)(?:\s+(?:AS\s+)?(?!WHERE\b)(\w+))?\s*(?:WHERE\b|$)', p["body"], re.I)
    if not m or re.search(r"\bJOIN\b|,", p["body"][:m.end()], re.I):
        return None
    table, alias = m.group(2).lower(), (m.group(3) or "")
    cols = [_strip(c, table, alias) for c in split_list(p["cols"])]
    if not cols or any(re.search(r"\bSELECT\b|\*", c, re.I) and not re.match(r"^\s*count\s*\(\s*\*\s*\)", c, re.I) for c in cols):
        return None
    kind, filt = "columns", ""
    if len(cols) == 1 and COUNT.match(cols[0]):
        kind, filt = "count", (COUNT.match(cols[0]).group("f") or "").strip()
    elif any(re.search(r"\b(?:count|sum|avg|min|max|array_agg|string_agg|json_agg|bool_or|bool_and)\s*\(", c, re.I) for c in cols):
        return None
    where = p["body"][p["where"][0] + 5:p["where"][1]] if p["where"] else ""
    conj = [{"text": _strip(c, table, alias), "norm": _norm(_strip(c, table, alias)), "slots": _slots(c)} for c in _conjuncts(where)] if where else []
    return {"table": table, "alias": alias, "kind": kind, "cols": cols, "filt": filt, "conj": conj, "tail": _norm(p["tail"])}


def subqueries(sql: str) -> list[str]:
    """The scalar count subqueries of a statement (`(SELECT count(*) FROM t WHERE ...)` inside an UPDATE or a SELECT)."""
    from .substring import _balanced
    out = []
    for m in re.finditer(r"\(\s*SELECT\s+count\s*\(", sql or "", re.I):
        end = _balanced(sql, m.start())
        if end > 0:
            out.append(sql[m.start() + 1:end].strip())
    return out


# --------------------------------------------------------------------------- values

def _args_after(lines: list[str], line: int, end_line: int) -> list[str]:
    """The argument list a driver call passes after its SQL text (`query(sql, [a, b])`, `execute(sql, (a, b))`)."""
    from .substring import _balanced
    text = "\n".join(lines[max(0, line - 1):min(len(lines), end_line + 8)])
    m = re.search(r"[`'\"]\s*,\s*([\[(])", text)
    if not m:
        return []
    end = _balanced(text, m.start(1)) if m.group(1) == "(" else _square(text, m.start(1))
    return [a.strip() for a in split_list(text[m.start(1) + 1:end])] if end > 0 else []


def _square(text: str, at: int) -> int:
    depth = 0
    for i in range(at, len(text)):
        if text[i] in "[(":
            depth += 1
        elif text[i] in "])":
            depth -= 1
            if depth == 0:
                return i
    return -1


def _fn_at(lines: list[str], i: int) -> tuple[str, int]:
    """(name, 0-based line) of the function whose body holds line i, by the nearest definition above it."""
    for j in range(min(i, len(lines) - 1), -1, -1):
        m = FN_DEF.match(lines[j])
        if m:
            name = next(g for g in m.groups() if g)
            if name not in NOT_FN:
                return name, j
    return "", -1


def _params_of(lines: list[str], at: int) -> list[str]:
    """Parameter names of the definition at line `at` (up to its first `{` or `:` ending the signature)."""
    text = " ".join(lines[at:at + 12])
    m = re.search(r"\(", text)
    if not m:
        return []
    end = _square(text, m.start())
    out = []
    for p in split_list(text[m.start() + 1:end]) if end > 0 else []:
        n = re.match(r"\s*(?:\.\.\.)?(?:self\b|cls\b)?\s*(\w+)", p)
        if n and n.group(1) not in ("self", "cls"):
            out.append(n.group(1))
    return out


# --------------------------------------------------------------------------- paths

def _reads(inventory: dict, engine: str) -> tuple[list[dict], dict]:
    """Every read that can join a group, and the writing sites by (file, symbol)."""
    reads, writes = [], {}
    for s in inventory.get("call_sites") or []:
        if s.get("is_test") or s.get("role") in ("migration", "test"):
            continue
        for t in s.get("writes") or []:
            writes.setdefault((s.get("file"), s.get("symbol") or ""), []).append({"site": s, "table": bare(t)})
        sql = s.get("sql") or ""
        eng = s.get("engine") or engine
        if eng != "postgres":
            continue
        texts = ([sql] if s.get("statement") == "select" else []) + subqueries(sql)
        for k, text in enumerate(texts):
            r = read_of(text)
            if r is None or (r["table"] not in [bare(t) for t in s.get("tables") or []] and s.get("tables")):
                continue
            reads.append({**r, "site": s, "part": k, "sql": text})
    return reads, writes


def _hot(s: dict, cfg: dict) -> tuple[str, str]:
    """(path, why): every_request, per_item, schedule or ''."""
    for lc in s.get("loop_context") or []:
        if lc.get("kind") in ("per-item", "per-item driven by a query") and lc.get("uses_loop_var") is not False:
            return "per_item", f"in a per-item loop at {lc.get('file')}:{lc.get('line')}"
    orgs = s.get("origins") or []
    http0 = {o.get("name") for o in orgs if o.get("kind") == "http" and int(o.get("hops") or 0) == 0}
    many = int(cfg.get("together_every_request_routes") or 5)
    if len(http0) >= many or (int(s.get("origin_count") or 0) >= many * 4 and all(o.get("kind") == "http" for o in orgs) and
                              all(int(o.get("hops") or 0) == 0 for o in orgs)):
        return "every_request", f"run on every request of {max(len(http0), int(s.get('origin_count') or 0))} routes (middleware)"
    for o in orgs:
        if o.get("kind") == "job" and o.get("schedule"):
            return "schedule", f"scheduled job {o.get('name')}"
    return "", ""


def plans(inventory: dict, rank: dict, cfg: dict, root=None) -> list[dict]:
    engine = rank.get("engine") or ""
    reads, writes = _reads(inventory, engine)
    if len(reads) < 2:
        return []
    root = Path(root) if root is not None else None
    lines_of: dict = {}

    def lines(file):
        if file not in lines_of:
            try:
                lines_of[file] = (root / file).read_text(errors="replace").splitlines() if root else []
            except OSError:
                lines_of[file] = []
        return lines_of[file]

    by_fn: dict[tuple, list[dict]] = {}
    for r in reads:
        by_fn.setdefault((r["site"].get("file"), r["site"].get("symbol") or ""), []).append(r)
    tables = {r["table"] for r in reads}
    # the paths: each function's own reads, then each function that calls another one directly (in its own file)
    paths: dict[tuple, list[dict]] = {}
    for (file, sym), rs in by_fn.items():
        for r in rs:
            line = int(r["site"].get("line") or 0)
            paths.setdefault((file, sym), []).append({**r, "pos": (line, 0, r["part"]), "at": f"{file}:{line}", "via": None})
    syms: dict[str, set] = {}
    for s in inventory.get("call_sites") or []:
        if s.get("symbol"):
            syms.setdefault(s.get("file"), set()).add(s["symbol"])
    names = {}
    for (file, sym) in set(by_fn) | set(writes):
        if short(sym):
            names.setdefault(short(sym), []).append((file, sym))
    if root is not None and names:
        call = re.compile(r"\b(" + "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True) if len(n) > 2) + r")\s*\(")
        for file in {f for f, _s in by_fn} | {f for f, _s in writes} | {s.get("file") for s in inventory.get("call_sites") or []
                                                                      if (s.get("origins") or [])}:
            ls = lines(file)
            for i, text in enumerate(ls):
                if len(text) > 400 or not any(n in text for n in names):
                    continue
                for m in call.finditer(text):
                    if FN_DEF.match(text) and m.start() < text.find("(") + 1:
                        continue        # the definition itself
                    caller, at = _fn_at(ls, i)
                    if not caller or caller == m.group(1):
                        continue
                    sym = next((s for s in syms.get(file, ()) if short(s) == caller), None) or caller
                    for (cf, cs) in names[m.group(1)]:
                        args = _call_args("\n".join(ls[i:i + 12])[m.end() - 1:], 0)
                        own = by_fn.get((cf, cs), [])
                        for r in own:
                            if sum(1 for x in own if x["table"] == r["table"]) > 1:
                                continue    # a callee that reads the table more than once (branches, retries): its own path
                            if r["site"].get("file") == file and (r["site"].get("symbol") or "") == sym:
                                continue
                            cline = int(r["site"].get("line") or 0)
                            paths.setdefault((file, sym), []).append({**r, "pos": (i + 1, cline, r["part"]), "at": f"{file}:{i + 1}",
                                                                      "via": {"fn": cs, "file": cf, "args": args, "call_line": i + 1}})
                        for w in writes.get((cf, cs), []):
                            if w["table"] in tables:
                                paths.setdefault((file, sym), []).append({"write": w, "pos": (i + 1, int(w["site"].get("line") or 0), 0),
                                                                          "at": f"{file}:{i + 1}", "via": {"fn": cs, "file": cf}})
    for (file, sym), ws in writes.items():
        for w in ws:
            if w["table"] in tables:
                paths.setdefault((file, sym), []).append({"write": w, "pos": (int(w["site"].get("line") or 0), 0, 0),
                                                          "at": f"{file}:{w['site'].get('line')}", "via": None})
    # a closure defined inside a function runs within its span: its writes (and the writes it calls) count there
    for (file, sym), items in list(paths.items()):
        parts = sym.split(".")
        for k in range(1, len(parts)):
            parent = (file, ".".join(parts[:k]))
            if parent in paths and parent != (file, sym):
                paths[parent] += [x for x in items if "write" in x]
    from ..engines.pg_hints import TESTISH
    out: list[dict] = []
    seen: set = set()
    for (file, sym), items in paths.items():
        if TESTISH.search(str(file or "")):
            continue
        items.sort(key=lambda x: x["pos"])
        for g in _groups(items, file, sym, lines):
            key = tuple(sorted((r["site"].get("id"), r["part"]) for r in g["reads"]))
            if key in seen:
                continue
            seen.add(key)
            out.append(_plan(g, file, sym, rank, cfg))
    return out


def _call_args(text: str, open_at: int) -> list[str]:
    end = _square(text, open_at)
    return [a.strip() for a in split_list(text[open_at + 1:end])] if end > 0 else []


def _value(r: dict, slot: str, file: str, sym: str, lines) -> str:
    """The text of the value a slot takes, as the path's own function sees it."""
    s = r["site"]
    v = slot
    if re.match(r"^\$\d+$|^%s$|^\?$", slot):
        args = _args_after(lines(s.get("file")), int(s.get("line") or 0), int(s.get("end_line") or s.get("line") or 0))
        n = int(slot[1:]) - 1 if slot.startswith("$") else None
        if n is not None and 0 <= n < len(args):
            v = args[n]
        elif args and n is None:
            v = "|".join(args)
        else:
            v = f"{slot}@{s.get('id')}"
    via = r.get("via")
    if via and via.get("args") is not None:
        ls = lines(via["file"])
        at = next((i for i in range(min(int(s.get("line") or 1) - 1, len(ls) - 1), -1, -1) if FN_DEF.match(ls[i]) and
                   short(via["fn"]) in ls[i]), -1)
        params = _params_of(ls, at) if at >= 0 else []
        head = re.match(r"^(\w+)(.*)$", v)
        if head and head.group(1) in params and params.index(head.group(1)) < len(via["args"]):
            v = via["args"][params.index(head.group(1))] + head.group(2)
    # one assignment in the path's own function, above the first use: `res.locals.userId = user.id`
    ls = lines(file)
    if ls and re.match(r"^[\w.\[\]'\"]+$", v):
        m = None
        for t in ls:
            mm = re.match(rf"^\s*(?:const\s+|let\s+|var\s+)?{re.escape(v)}\s*=\s*([\w.]+)\s*;?\s*$", t)
            if mm:
                m = mm
        if m:
            v = m.group(1)
    return re.sub(r"\s+", "", v)


def _groups(items: list[dict], file: str, sym: str, lines) -> list[dict]:
    """Groups of reads on one path with one table and one filter, split where the table is written."""
    out = []
    reads = [x for x in items if "write" not in x]
    by_key: dict[tuple, list[dict]] = {}
    for r in reads:
        vals = tuple(_value(r, slot, file, sym, lines) for c in r["conj"] for slot in c["slots"])
        r = {**r, "values": vals}
        if r["kind"] == "columns":
            key = ("columns", r["table"], tuple(c["norm"] for c in r["conj"]), vals, r["tail"])
        else:
            eq = tuple(c["norm"] for c in r["conj"] if c["slots"])
            key = ("count", r["table"], eq, vals, r["tail"])
        if not r["conj"] or not any(c["slots"] for c in r["conj"]):
            continue        # no filter value: a whole-table read or a constant filter, not "the same row by the same key"
        by_key.setdefault(key, []).append(r)
    ls = lines(file)
    words = lambda w: (f"{w['write']['site'].get('file')}:{w['write']['site'].get('line')}"
                       + (f" (through {short(w['via']['fn'])} at {w['at']})" if w.get("via") else ""))
    for key, rs in by_key.items():
        if len({(r["site"].get("id")) for r in rs}) < 2:
            continue        # one statement: one round trip
        made, cuts = [], []
        for seg in _segments(rs, ls):
            # a write to the table between two reads of a segment splits it there
            parts, cur = [], [seg[0]]
            for r in seg[1:]:
                between = [x for x in items if "write" in x and cur[-1]["pos"] < x["pos"] < r["pos"] and x["write"]["table"] == key[1]]
                cut = [w for w in between if _splits(w, cur + [r], key)]
                if cut:
                    cuts += cut
                    parts.append(cur)
                    cur = [r]
                else:
                    cur.append(r)
            parts.append(cur)
            for part in parts:
                if len({r["site"].get("id") for r in part}) < 2:
                    continue
                between = [x for x in items if "write" in x and part[0]["pos"] < x["pos"] < part[-1]["pos"] and x["write"]["table"] == key[1]]
                g = {"kind": key[0], "table": key[1], "reads": part, "values": key[3], "tail": key[4], "writes_between": [], "path": (file, sym),
                     "notes": [f"{words(w)} updates only columns no later read selects" for w in between]}
                made.append(g)
        if cuts:
            later = [r for r in rs if not any(r is x for g in made for x in g["reads"])]
            note = (f"the table is written at {words(cuts[0])}; the read" + ("s" if len(later) > 1 else "") + " at "
                    + ", ".join(r["at"] for r in later[:4]) + " after it are not merged") if later else ""
            for g in made:
                g["notes"] = g["notes"] + ([note] if note else [])
            if not made:
                out.append({"kind": key[0], "table": key[1], "reads": rs, "values": key[3], "tail": key[4], "path": (file, sym),
                            "writes_between": [words(w) for w in cuts]})
        out += made
    return out


def _indent(ls: list[str], n: int) -> int:
    t = ls[n - 1] if 0 < n <= len(ls) else ""
    return len(t) - len(t.lstrip())


def _opener(ls: list[str], n: int) -> int:
    """The line (1-based) of the nearest line above n that is indented less: the block n sits in."""
    own = _indent(ls, n)
    for j in range(n - 1, 0, -1):
        if ls[j - 1].strip() and _indent(ls, j) < own:
            return j
    return 0


def _segments(rs: list[dict], ls: list[str]) -> list[list[dict]]:
    """Runs of reads that follow one another on every path: the next read sits in a block that was open before the first
    read of the run (a fallback inside an error branch opened after it does not), and no return, throw, break or continue at the previous read's level lies
    between them (an early-return branch and the code after it are two paths)."""
    if not ls:
        return [rs]
    segs = [[rs[0]]]
    for r in rs[1:]:
        seg = segs[-1]
        a, b = seg[-1]["pos"][0], r["pos"][0]
        ok = (a < b or (a == b and seg[-1]["site"].get("id") == r["site"].get("id"))) and _opener(ls, b) < seg[0]["pos"][0] and not any(
            re.match(r"\s*(?:return|throw|continue|break)\b", ls[j]) and _indent(ls, j + 1) <= _indent(ls, a) for j in range(a, b - 1))
        if ok:
            seg.append(r)
        else:
            segs.append([r])
    return segs


def _splits(w: dict, rs: list[dict], key: tuple) -> bool:
    s = w["write"]["site"]
    sql = s.get("sql") or ""
    if s.get("statement") != "update":
        return True         # an INSERT or a DELETE: a row may appear or go
    m = re.search(r"\bSET\b(.*?)(?:\bWHERE\b|\bRETURNING\b|$)", sql, re.I | re.S)
    if not m or key[0] == "count":
        return True
    set_cols = {bare(x.split("=")[0].strip()) for x in split_list(m.group(1)) if "=" in x}
    later = {bare(re.sub(r"\s+AS\s+.*$", "", c, flags=re.I)) for r in rs if r["pos"] > w["pos"] for c in r["cols"]}
    return bool(set_cols & later)


def _plan(g: dict, file: str, sym: str, rank: dict, cfg: dict) -> dict:
    rs = g["reads"]
    first = rs[0]["site"]
    places = [{"file": r["site"].get("file"), "line": r["site"].get("line"), "site_id": r["site"].get("id"), "at": r["at"],
               "sql": re.sub(r"\s+", " ", r["sql"])[:300]} for r in rs]
    path, why = "", ""
    for r in rs:
        path, why = _hot(r["site"], cfg)
        if path:
            break
    plan = {"rule": "together", "file": file, "line": int(rs[0]["at"].split(":")[-1]), "symbol": sym or first.get("symbol"),
            "engine": first.get("engine") or rank.get("engine") or "", "tables": [g["table"]], "column": g["table"],
            "form": g["kind"], "places": places[:12], "reads": len(rs), "path": path, "path_why": why,
            "site_id": first.get("id"), "values": list(g["values"])[:6]}
    if g.get("notes"):
        plan["notes"] = g["notes"][:4]
    if g["writes_between"]:
        plan.update(skip="together_write_between", why="the table is written between the reads: " + "; ".join(g["writes_between"][:3]))
        return plan
    defs = definitions(rank)
    d = defs.get(g["table"])
    if d is None:
        plan["skip"] = "sandbox_table_not_loaded"
        return plan
    have = set(columns_of(d))
    common = [c for c in rs[0]["conj"] if all(c["norm"] in [x["norm"] for x in r["conj"]] for r in rs)]
    eqs = []
    for c in common:
        if not c["slots"]:
            continue
        m = re.match(r'^\s*"?(\w+)"?\s*=\s*' + "(?:" + SLOT.pattern + r")\s*$", c["text"])
        if not m or m.group(1).lower() not in have:
            plan.update(skip="no_candidate", why=f"the filter {c['text'][:80]} is not an equality on a column")
            return plan
        eqs.append(m.group(1).lower())
    extras = []
    for r in rs:
        ex = [c["text"] for c in r["conj"] if c["norm"] not in [x["norm"] for x in common]]
        if any(_slots(x) for x in ex):
            plan.update(skip="no_candidate", why="what differs between the counts takes a value at run time")
            return plan
        extras.append(" AND ".join(f"({x})" for x in ex + ([r["filt"]] if r["filt"] else [])))
    cols = [[c for c in r["cols"]] for r in rs]
    if g["kind"] == "columns" and any(not re.fullmatch(r'\s*"?\w+"?\s*', c) or bare(c) not in have for cc in cols for c in cc):
        plan.update(skip="no_candidate", why="a selected column is an expression or not in the table")
        return plan
    plan.update(table_name=d["name"], eq=[spelled(d, c) for c in eqs], common=[_strip_slots(c["text"], d) for c in common if not c["slots"]],
                extras=extras, cols=[[spelled(d, bare(c)) for c in cc] for cc in cols] if g["kind"] == "columns" else [],
                tail=_tail(rs[0]["sql"]))
    return plan


def _strip_slots(text: str, d: dict) -> str:
    return text


def _tail(sql: str) -> str:
    p = split_select(sql) or {}
    return re.sub(r"\s+", " ", SLOT.sub("1000", p.get("tail") or "")).strip()


# --------------------------------------------------------------------------- the sandbox

def statements(plan: dict, q, values: dict) -> tuple[list[str], str]:
    """(each original statement, the merged one) for the chosen filter values."""
    lit = lambda v: "NULL" if v is None else "'" + str(v).replace("'", "''") + "'"
    where = [f'"{c}" = {lit(values.get(c))}' for c in plan["eq"]] + list(plan.get("common") or [])
    t = q(plan["table_name"])
    base = " AND ".join(where) or "TRUE"
    tail = plan.get("tail") or ""
    if plan["form"] == "columns":
        orig = [f"SELECT {', '.join(chr(34) + c + chr(34) for c in cc)} FROM {t} WHERE {base} {tail}".strip() for cc in plan["cols"]]
        allc = list(dict.fromkeys(c for cc in plan["cols"] for c in cc))
        merged = f"SELECT {', '.join(chr(34) + c + chr(34) for c in allc)} FROM {t} WHERE {base} {tail}".strip()
        return orig, merged
    orig = [f"SELECT count(*) AS n FROM {t} WHERE {base}" + (f" AND {ex}" if ex else "") for ex in plan["extras"]]
    merged = "SELECT " + ", ".join(f"count(*) FILTER (WHERE {ex}) AS c{i}" if ex else f"count(*) AS c{i}"
                                   for i, ex in enumerate(plan["extras"])) + f" FROM {t} WHERE {base}"
    return orig, merged


def run(sb, plan: dict, cfg: dict, profile, log) -> dict:
    from .common import number, tx_run
    if getattr(sb, "engine", "") != "postgres" or not hasattr(sb, "_psql"):
        return {"skip": "other_engine_run"}
    t = sb._q(plan["table_name"])
    values = {}
    for c in plan["eq"]:
        top = sb.rows(f'SELECT "{c}"::text AS v FROM {t} WHERE "{c}" IS NOT NULL GROUP BY 1 ORDER BY count(*) DESC, 1 LIMIT 1')
        if not top:
            return {"skip": "sandbox_could_not_run", "error": f"no value of {c} in the sandbox's rows"}
        values[c] = top[0]["v"]
    orig, merged = statements(plan, sb._q, values)
    runs = max(int(cfg["runs"]), 1)
    items = [("rows", s) for s in orig] + [("rows", merged)] + [("explain", s) for s in orig] + [("explain", merged)]
    got = tx_run(sb, "", items, runs)
    n = len(orig)
    rows, mrows, plans_b, after = got[:n], got[n], got[n + 1:2 * n + 1], got[2 * n + 1]
    same = True
    key = lambda rr: sorted(json.dumps(x, sort_keys=True, default=str) for x in rr)
    if plan["form"] == "columns":
        for i, cc in enumerate(plan["cols"]):
            proj = [{c: r.get(c) for c in cc} for r in mrows]
            same = same and key(proj) == key(rows[i])
    else:
        m = mrows[0] if mrows else {}
        for i in range(n):
            same = same and number(rows[i]) == m.get(f"c{i}")
    before = {"ok": all(p.get("ok") for p in plans_b), "read_bytes": sum(p.get("read_bytes") or 0 for p in plans_b),
              "read_rows": sum(p.get("read_rows") or 0 for p in plans_b), "duration_ms": round(sum(p.get("duration_ms") or 0 for p in plans_b), 3)}
    out = {"before": before, "after": after, "same_values": same, "round_trips": [n, 1], "statements": orig, "merged": merged,
           "rows": [len(r) for r in rows], "values": values}
    out["summary"] = (f"{n} reads -> 1: round trips {n} -> 1; read {before['read_bytes']:,} -> {after.get('read_bytes', 0):,} B; "
                      f"server time {before['duration_ms']} -> {after.get('duration_ms')} ms (loopback: a lower bound)")
    return out


def outcome(plan: dict, r: dict) -> dict:
    b, a = r.get("before") or {}, r.get("after") or {}
    if not b.get("ok") or not a.get("ok"):
        return done("sandbox_could_not_run", error=(b.get("error") or a.get("error") or "")[:200])
    ev = {"round_trips": r.get("round_trips"), "read_bytes": [b.get("read_bytes"), a.get("read_bytes")],
          "read_rows": [b.get("read_rows"), a.get("read_rows")], "duration_ms": [b.get("duration_ms"), a.get("duration_ms")],
          "path": plan.get("path") or "", "path_why": plan.get("path_why") or "", "merged": r.get("merged"),
          "notes": (plan.get("notes") or []) + ["the sandbox is on the loopback: the time saved is a lower bound for a networked "
                                                 "database, and far below an HTTP round trip to a hosted API"]}
    if not r.get("same_values"):
        return done("together_values_differ", **ev)
    if not plan.get("path"):
        return {**done("negligible_gain", **ev), "evidence": {**ev, "verified": True, "was": "together_verified",
                                                              "worth": {"why": "not on every request, in a per-item loop or on a schedule"}}}
    return done("together_verified", **ev)
