"""Text helpers the statement-shape rules share: top-level clauses of a SELECT, table definitions, parameter values."""

from __future__ import annotations

import json
import re

from ..yesno import _find_top, _top_level

CLAUSES = ("WHERE", "GROUP", "HAVING", "WINDOW", "ORDER", "LIMIT", "OFFSET", "FOR", "SETTINGS", "FORMAT", "UNION", "INTERSECT", "EXCEPT")
PARAM = re.compile(r"\{(\w+)\s*:\s*([^{}]+?)\}")


def bare(name: str) -> str:
    return (name or "").replace('"', "").replace("`", "").split(".")[-1].lower()


def find_top(sql: str, word: str, start: int = 0) -> int:
    return _find_top(sql, word, start)


def top_depths(sql: str) -> dict[int, int]:
    return dict(_top_level(sql))


def clause_end(sql: str, start: int, words=CLAUSES) -> int:
    """Where the clause that starts at `start` ends: the next top-level clause keyword, or the end."""
    end = len(sql)
    for w in words:
        j = find_top(sql, w, start + 1)
        if j > start:
            end = min(end, j)
    return end


def split_select(sql: str) -> dict | None:
    """{cols, body (FROM up to ORDER/LIMIT/OFFSET), where (start, end) or None, order, limit, offset, tail} of a plain SELECT."""
    s = sql.strip().rstrip(";")
    if not re.match(r"^\s*SELECT\b", s, re.I):
        return None
    frm = find_top(s, "FROM")
    if frm < 0:
        return None
    head = re.match(r"^\s*SELECT\s+", s, re.I).group(0)
    cols = s[len(head):frm].strip()
    cut = len(s)
    for w in ("ORDER", "LIMIT", "OFFSET", "FOR", "SETTINGS", "FORMAT"):
        j = find_top(s, w, frm)
        if j >= 0:
            cut = min(cut, j)
    body = s[frm:cut].rstrip()
    tail = s[cut:]
    order = ""
    o = find_top(tail, "ORDER")
    if o >= 0:
        e = clause_end(tail, o, ("LIMIT", "OFFSET", "FOR", "SETTINGS", "FORMAT"))
        order = re.sub(r"^ORDER\s+BY\s+", "", tail[o:e].strip(), flags=re.I)
    lim = re.search(r"\bLIMIT\s+(\{\w+\s*:[^{}]+\}|\d+|\$\d+|\?)", tail, re.I)
    off = re.search(r"\bOFFSET\s+(\{\w+\s*:[^{}]+\}|\d+|\$\d+|\?)", tail, re.I)
    w = find_top(body, "WHERE")
    where = (w, clause_end(body, w, ("GROUP", "HAVING", "WINDOW", "UNION", "INTERSECT", "EXCEPT"))) if w >= 0 else None
    return {"sql": s, "cols": cols, "body": body, "where": where, "order": order, "limit": lim.group(1) if lim else None,
            "offset": off.group(1) if off else None, "tail": tail,
            "grouped": any(find_top(body, x) >= 0 for x in ("GROUP", "HAVING", "UNION", "INTERSECT", "EXCEPT")),
            "distinct": bool(re.match(r"^\s*DISTINCT\b", cols, re.I))}


def add_where(body: str, cond: str) -> str:
    """`body` (FROM ... [WHERE ...] [GROUP ...]) with `cond` and-ed to its top-level WHERE (or a new one)."""
    w = find_top(body, "WHERE")
    if w < 0:
        e = clause_end(body, 0, ("GROUP", "HAVING", "WINDOW", "UNION", "INTERSECT", "EXCEPT"))
        return body[:e].rstrip() + f" WHERE {cond} " + body[e:]
    e = clause_end(body, w, ("GROUP", "HAVING", "WINDOW", "UNION", "INTERSECT", "EXCEPT"))
    inner = body[w + len("WHERE"):e].strip()
    return body[:w] + f"WHERE ({inner}) AND {cond} " + body[e:]


def split_list(text: str) -> list[str]:
    out, depth, cur, quote = [], 0, "", ""
    for c in text:
        if quote:
            cur += c
            if c == quote:
                quote = ""
            continue
        if c in "'\"`":
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        if c == "," and depth == 0:
            out.append(cur.strip())
            cur = ""
            continue
        cur += c
    if cur.strip():
        out.append(cur.strip())
    return out


# --------------------------------------------------------------------------- table definitions

def definitions(rank: dict | None) -> dict[str, dict]:
    return {bare(d["name"]): d for d in (rank or {}).get("table_definitions") or [] if d.get("name")}


def columns_of(defn: dict) -> dict[str, str]:
    """{column (lower case): its definition text} of a loaded table."""
    from ..rank import _columns
    got = _columns(defn.get("create_sql") or "", defn.get("name") or "")
    return {c.lower(): t for c, t in (got[1] if got else {}).items()}


def spelled(defn: dict, col: str) -> str:
    """The column as its definition spells it (`workspaceId`), for SQL the rules write quoted: the lower-case name is only
    for matching. `col` itself when the definition does not have it."""
    from ..rank import _columns
    got = _columns(defn.get("create_sql") or "", defn.get("name") or "")
    return next((c for c in (got[1] if got else {}) if c.lower() == col.lower()), col)


def primary_key(defn: dict) -> list[str]:
    """The table's primary key columns (a column marked PRIMARY KEY, or a PRIMARY KEY (...) clause); [] when none."""
    sql = defn.get("create_sql") or ""
    m = re.search(r"PRIMARY\s+KEY\s*\(([^)]*)\)", sql, re.I)
    if m:
        return [bare(c.strip()) for c in m.group(1).split(",") if c.strip()]
    for col, text in columns_of(defn).items():
        if re.search(r"\bPRIMARY\s+KEY\b", text, re.I):
            return [col]
    return []


def not_null(defn: dict, col: str) -> bool:
    text = columns_of(defn).get(col.lower(), "")
    return bool(re.search(r"\bNOT\s+NULL\b|\bPRIMARY\s+KEY\b", text, re.I))


# --------------------------------------------------------------------------- running

def params_for(sb, cand: dict, profile: dict | None, defs: dict | None = None) -> dict | None:
    from ..yesno import _params
    syn = cand.get("synthesized") or {}
    if defs and syn and getattr(sb, "engine", "") == "postgres" and hasattr(sb, "_q"):
        # a value read from the sandbox for a parameter: the table and the column as the definition spells them, quoted
        # (a mixed-case name unquoted folds to lower case and does not exist)
        fixed = {}
        for name, where in syn.items():
            d = defs.get(bare(str(where.get("table") or "")))
            fixed[name] = {**where, "table": sb._q(d["name"]), "column": f'"{spelled(d, str(where.get("column") or ""))}"'} if d else where
        cand = {**cand, "synthesized": fixed}
    return _params(sb, {"cand": cand}, profile)


def pg_json(sb, statements: list[str]) -> list:
    """Each statement's json result (one psql session; statements are wrapped by the caller)."""
    from ..engines.postgres import MARK
    script = sb.SESSION + "".join(f"\\echo {MARK}\n{s.strip().rstrip(';')};\n" for s in statements)
    return [json.loads(c) for c in [c.strip() for c in sb._psql(script).split(MARK)[1:]] if c]


EQ_PARAM = re.compile(r'([\w."]+)\s*=\s*\{(\w+)\s*:[^{}]+\}')


def share_setup(sb, sql: str, params: dict, defs: dict, share: float) -> tuple[str, dict]:
    """(an UPDATE that makes `share` of the main table's rows match the statement's equality filters, what it did).

    The generated data spreads a tenant's or a parent's rows over many values (a few hundred rows per project at 10,000
    rows): a count, a page walk or a delete then looks cheap. Production has large tenants. The UPDATE sets the filtered
    columns of `share` of the rows (the first by primary key, so a second run picks the same) to the run's values; it runs
    inside a transaction that is rolled back. "" when the statement has no equality filter on its main table."""
    p = split_select(sql) or {"body": sql}
    m = re.search(r'\b(?:FROM|UPDATE|DELETE\s+FROM)\s+([\w."]+)', p.get("body") or sql, re.I)
    if not m:
        return "", {}
    table = bare(m.group(1))
    d = defs.get(table)
    if d is None:
        return "", {}
    cols = columns_of(d)
    sets = {}
    for ref, name in EQ_PARAM.findall(sql):
        col = bare(ref)
        if col in cols and name in params and col not in primary_key(d):
            sets[spelled(d, col)] = params[name]
    if not sets:
        return "", {}
    n = number(sb.rows(f"SELECT count(*) AS n FROM {sb._q(d['name'])}")) or 0
    k = int(n * share)
    if k < 2:
        return "", {}
    order = ", ".join(f'"{spelled(d, c)}"' for c in primary_key(d)) or "ctid"
    lit = lambda v: "NULL" if v is None else "'" + str(v).replace("'", "''") + "'"
    t = sb._q(d["name"])
    upd = (f"UPDATE {t} SET " + ", ".join(f'"{c}" = {lit(v)}' for c, v in sets.items())
           + f" WHERE ctid IN (SELECT ctid FROM {t} ORDER BY {order} LIMIT {k});\nANALYZE {t};\n")
    return upd, {"table": table, "rows": k, "of": n, "columns": sorted(sets)}


def tx_run(sb, setup: str, items: list[tuple[str, str]], runs: int = 1) -> list:
    """In one transaction that is rolled back: `setup`, then each (mode, sql): `explain` -> the read numbers of the best of
    `runs` timed runs (after one warm-up), `rows` -> the rows. PostgreSQL."""
    from ..engines.postgres import MARK, walk_plan, _total
    parts = [sb.SESSION, "BEGIN;\n", setup]
    for mode, sql in items:
        text = sb.frozen(sql.strip().rstrip(";"))
        if mode == "explain":
            parts += [f"\\echo {MARK}\nEXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON) {text};\n" for _ in range(runs + 1)]
        else:
            parts.append(f"\\echo {MARK}\nSELECT coalesce(json_agg(t), '[]'::json) FROM ({text}) t;\n")
    parts.append("ROLLBACK;\n")
    chunks = [json.loads(c) for c in [c.strip() for c in sb._psql("".join(parts)).split(MARK)[1:]] if c]
    out, i = [], 0
    for mode, _sql in items:
        if mode != "explain":
            out.append(chunks[i])
            i += 1
            continue
        plans = [c[0] for c in chunks[i:i + runs + 1]]
        i += runs + 1
        timed = plans[1:] or plans
        best = min(timed, key=lambda p: float(p.get("Execution Time") or 0))
        root, scans, extra = best["Plan"], [], {}
        walk_plan(root, scans, extra)
        out.append({"ok": True, "read_rows": sum(s["rows"] for s in scans),
                    "read_bytes": (int(root.get("Shared Hit Blocks") or 0) + int(root.get("Shared Read Blocks") or 0)) * getattr(sb, "block_size", 8192),
                    "result_rows": int(round(_total(root, "Actual Rows"))), "duration_ms": round(float(best.get("Execution Time") or 0), 3),
                    "runs_ms": [round(float(p.get("Execution Time") or 0), 3) for p in timed],
                    "temp_blocks": int(root.get("Temp Read Blocks") or 0) + int(root.get("Temp Written Blocks") or 0),
                    "memory_bytes": int(extra.get("memory_kb", 0)) * 1024})
    return out


def number(rows: list[dict]):
    if not rows:
        return None
    v = next(iter(rows[0].values()))
    try:
        return int(v)
    except (TypeError, ValueError):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None


def reads(m) -> dict:
    out = {"ok": bool(m.ok), "read_rows": int(m.read_rows or 0), "read_bytes": int(m.read_bytes or 0),
           "duration_ms": round(float(m.duration_ms or 0), 3), "result_rows": int(m.result_rows or 0)}
    if getattr(m, "runs", None):
        out["runs_ms"] = [round(float(x), 3) for x in m.runs]
    if getattr(m, "memory_bytes", None):
        out["memory_bytes"] = int(m.memory_bytes)
    if getattr(m, "temp_blocks", None):
        out["temp_blocks"] = int(m.temp_blocks)
    if getattr(m, "keys_examined", None) is not None:      # MongoDB: index keys examined beside documents (read_rows)
        out["keys_examined"] = int(m.keys_examined)
    if not m.ok:
        out["error"] = str(m.error)[:300]
    return out


def less(before: dict, after: dict, pages: bool, ratio: float = 0.8) -> bool:
    """`after` reads clearly less than `before`: bytes (pages) on PostgreSQL, rows elsewhere."""
    key = "read_bytes" if pages else "read_rows"
    b, a = before.get(key) or 0, after.get(key) or 0
    return b > 0 and a <= b * ratio


def faster(before: dict, after: dict, min_gain: float, floor_ms: float) -> bool:
    """`after`'s repeated runs all beat `before`'s, by at least `min_gain` on the median, and `before` is above the floor."""
    rb, ra = before.get("runs_ms") or [before.get("duration_ms") or 0], after.get("runs_ms") or [after.get("duration_ms") or 0]
    mb, ma = sorted(rb)[len(rb) // 2], sorted(ra)[len(ra) // 2]
    return min(rb) >= floor_ms and max(ra) < min(rb) and ma * min_gain <= mb
