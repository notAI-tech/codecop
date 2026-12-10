"""lost_update: a write that can undo a change made by another request between its read and its write.

Places, one per function (the question reads the whole flow): (1) a field changed relative to its own read value in code
(`obj.n += x`, `obj.n = obj.n - x`) and then saved; (2) fields merged from the request and an earlier read
(`patch.x ?: current.x`) and written back; (3) an update whose new value is computed from a row read earlier in the
function; (4) a write by id after the function read the row and branched on it, or chose rows by status and writes the
status, with the condition not in the write's WHERE; (5) a whole-row save of an object loaded in the same function (GORM
Save, TypeORM/Django save). A function that locks rows or checks a version is not a place. Also (6) an UPDATE or ORM data
object that sets a quantity-like column (stock, balance, quantity, credits, seats...) to an absolute value, and (7) an
UPDATE that changes a status the function checked earlier, with the status not in the WHERE.
"""

from __future__ import annotations

import re

from . import place

GUARD = re.compile(r"(?i)select_for_update|with_for_update|for\s+update|FOR NO KEY UPDATE|clause\.Locking|\bF\(\s*['\"]|"
                   r"\bincrement\b|\bdecrement\b|gorm\.Expr|\bversion\b|optimistic|lock\s*:|pessimistic|LockMode|\$inc\b|"
                   r"\bincr(?:by)?\b|sql`[^`]*[+-]")
LOCK = re.compile(r"(?i)select_for_update|with_for_update|for\s+update|FOR NO KEY UPDATE|clause\.Locking|\bversion\b|optimistic|"
                  r"lock\s*:|pessimistic|LockMode|forUpdate\(|\.lock\(")
QTY_COL = r"(?:stock|quantity|qty|balance|available\w*|remaining\w*|credits?|points|seats|inventory|on_?hand|reserved\w*|" \
          r"\w*_?count|\w*Count|tickets\w*|capacity|quota\w*|used\w*|pending\w*|expires?_?at|expiresAt|\w*ExpiresAt|valid_?until|amount_?due)"
REL_PY = re.compile(r"^\s*(?!self\b)(\w+)\.(\w+)\s*(?:[+-]=|=\s*\1\.\2\s*[+-])")
REL_GO = re.compile(r"^\s*(\w+)\.([A-Z]\w*)\s*(?:[+-]=|=\s*\1\.\2\s*[+-]|\+\+|--)")
REL_TS = re.compile(r"^\s*(?!this\b)(\w+)\.(\w+)\s*(?:[+-]=|=\s*\1\.\2\s*[+-]|\+\+|--)")
SAVE = re.compile(r"\.(?:save|flush|commit|update|Save|Updates|Update|persist|merge|put)\w*\s*\(|\bsession\.add\(")
UPD = re.compile(r"\.(?:update|updateOne|updateMany|save|set|Update|Updates|Save)\w*\(")
SQL_SET_ABS = re.compile(r"\bSET\b(?P<set>.*?)(?:\bWHERE\b|$)", re.I | re.S)
ORM_SET_ABS = re.compile(rf"\b(?P<col>{QTY_COL})\s*:\s*(?!\{{\s*(?:increment|decrement)|sql`)(?P<val>[^,}}\n]+)", re.I)
LOAD_GO = re.compile(r"\.(?:First|Take|Find|Last)\(\s*&(\w+)")
SAVE_GO = re.compile(r"\.Save\(\s*&?(\w+)\s*\)")
LOAD_TS = re.compile(r"(?:const|let)\s+(\w+)\s*=\s*await\s+[\w.$]*(?:[Rr]epo\w*|[Rr]epository|manager|Model)\.(?:findOne\w*|findBy\w*|findById)\(")
SAVE_TS = re.compile(r"\.save\(\s*(\w+)\s*\)")
LOAD_PY = re.compile(r"^\s*(\w+)\s*=\s*(?:await\s+)?[\w.]+\.objects(?:\.\w+\([^)]*\))*?\.(?:get|first)\(")
SAVE_PY = re.compile(r"^\s*(?:await\s+)?(\w+)\.a?save\(\s*\)")
MERGE = re.compile(r"\b(\w+)\.(\w+)\s*(?:\?:|\?\?|\|\|)\s*(\w+)\.\2\b|\b(\w+)\.(\w+)\s+if\s+\4\.\5\s+is\s+not\s+None\s+else\s+(\w+)\.\5\b")
WHERE_ID = re.compile(r"\bwhere\s*:\s*\{\s*id\s*:|\.where\(\s*\w+\.(?:ID|id)\.eq\(|\.Where\(\s*\"id\s*=|WHERE\s+id\s*=|"
                      r"\.filter\(\s*\w+\.id\s*==|\.filter_by\(\s*id\s*=|\bwhere\(\s*\w+\.id\s*==")
READ_ANY = re.compile(r"(?:const|let|var|val)?\s*(\w+)\s*(?:,\s*\w+\s*)?:?=\s*(?:await\s+)?[\w.$]*\.(?:findUnique\w*|findFirst\w*|findOne\w*|findById|"
                      r"findBy\w*|get\w*|Get\w*|Find\w*|first|First|Take|fetchOne|selectFrom)\(|^\s*(\w+)\s*=\s*(?:await\s+)?[\w.]+\.objects\.\w+\(")


def _has_guard(text: str) -> bool:
    return bool(GUARD.search(text))


def _in_function(s, f, lines, rel_rx):
    saved = [n for n in lines if SAVE.search(s.line(n))]
    for n in lines:
        m = rel_rx.match(s.line(n))
        if m and saved and max(saved) >= n and m.group(1) not in ("i", "j", "k", "idx", "n") \
                and not re.search(r"\b(?:increment|decrement|F\()", s.line(n)):
            return place("lost_update", s, n, [f"{m.group(1)}.{m.group(2)} changed from the value read, saved at line "
                                               f"{min(k for k in saved if k >= n)}; no lock or version in the function"])
    merges = [n for n in lines if MERGE.search(s.line(n))]
    if len(merges) >= 2 and any(SAVE.search(s.line(k)) or re.search(r"\.(?:set|execute)\(", s.line(k)) for k in lines if k > merges[0]):
        return place("lost_update", s, merges[0], [f"{len(merges)} fields merged from the request and an earlier read, then written; "
                                                   "no lock or version"])
    reads = {}
    for n in lines:
        m = READ_ANY.search(s.line(n))
        if m and (m.group(1) or m.group(2)):
            reads.setdefault(m.group(1) or m.group(2), n)
        a = re.match(r"^\s*(?:const|let|var|val)?\s*(\w+)\s*:?=\s*(\w+)\s*;?\s*$", s.line(n))
        if a and a.group(2) in reads:
            reads.setdefault(a.group(1), n)
    for n in lines:
        ln = s.line(n)
        if not (UPD.search(ln) or SAVE.search(ln)):
            continue
        stmt = " ".join(s.lines[n - 1:min(n + 14, f["end"])]).split(";")[0]
        if s.lang == "go":
            stmt = " ".join(s.lines[n - 1:min(n + 20, f["end"])])
            stmt = stmt[:stmt.find("})") + 2] if "})" in stmt else stmt
        wm = re.search(r"where\s*:\s*\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\}", stmt)
        where_txt = wm.group(0) if wm else ""
        data = stmt.replace(where_txt, "") if where_txt else stmt
        for v, at in reads.items():
            fields = {x for x in re.findall(rf"\b{re.escape(v)}\.(\w+)\b(?!\s*\()", data) if not re.search(r"(?i)^id$|id$|_id$", x)}
            if at < n and len(fields) >= 4:
                return place("lost_update", s, n, [f"{len(fields)} fields of {v} (read at line {at}) written back; no lock or version"])
        for v, at in reads.items():
            if at >= n:
                continue
            fields = [x for x in re.findall(rf"\b{re.escape(v)}\.(\w+)\b(?!\s*\()", data) if not re.search(r"(?i)^id$|id$|_id$", x)]
            if fields:
                return place("lost_update", s, n, [f"update computed from {v}.{fields[0]}, read at line {at}; no lock or conditional write"])
        if WHERE_ID.search(stmt):
            checked = [v for v, at in reads.items() if at < n and any(
                re.search(rf"(?:\bif\b|\?)[^\n]*\b{re.escape(v)}\.(?!id\b)\w+|\b{re.escape(v)}\.(?!id\b)\w+[^\n]*\?", s.line(k))
                or re.search(rf"=\s*{re.escape(v)}\.(?!id\b)\w+\s*;?\s*$", s.line(k)) for k in range(at + 1, n))]
            status_read = re.search(r"(?i)status\s*(?::\s*['\"\w]|===?|!==?|==|\bin\b)", s.span(f["start"], max(f["start"], n - 1)))
            if checked or (status_read and re.search(r"(?i)status", data) and not re.search(r"(?i)status", where_txt)):
                why = f"{checked[0]} read and checked first" if checked else "rows chosen by status, status written"
                return place("lost_update", s, n, [f"write by id after a read: {why}; the condition is not in the write's WHERE"])
    load_rx, save_rx = {"go": (LOAD_GO, SAVE_GO), "python": (LOAD_PY, SAVE_PY)}.get(s.lang, (LOAD_TS, SAVE_TS))
    loaded = {}
    for n in lines:
        for m in load_rx.finditer(s.line(n)):
            loaded.setdefault(m.group(1), n)
        m = save_rx.search(s.line(n))
        if m and m.group(1) in loaded and loaded[m.group(1)] < n:
            return place("lost_update", s, n, [f"whole row of {m.group(1)} written back (loaded at line {loaded[m.group(1)]}); "
                                               "every column from that read"])
    return None


def find(ctx) -> list[dict]:
    out = []
    for s in ctx.sources(("python", "go", "typescript", "java", "kotlin")):
        rel_rx = {"python": REL_PY, "go": REL_GO}.get(s.lang, REL_TS)
        for f in s.funcs:
            body = s.span(f["start"], f["end"])
            if LOCK.search(body) or f["end"] - f["start"] > 300:
                continue
            got = _in_function(s, f, list(range(f["start"], f["end"] + 1)), rel_rx)
            if got:
                out.append(got)
        # absolute value into a quantity-like column (ORM data objects)
        for n, m in s.finditer(ORM_SET_ABS):
            ln = s.line(n)
            val = m.group("val").strip()
            if re.search(r"\b(?:data|set|values|update\w*)\b", " ".join(s.lines[max(0, n - 4):n])) and not re.fullmatch(r"\d+|null|None|nil|true|false|0", val) \
                    and not re.search(rf"\b{re.escape(m.group('col'))}\b\s*[+-]", val) and not _has_guard(s.body(n)[0]) \
                    and not re.search(r"(?i)\b(?:where|select|orderBy|include|create)\s*:", ln):
                out.append(place("lost_update", s, n, [f"{m.group('col')} set to an absolute value: {ln.strip()[:140]}"]))
    # statements: absolute quantity columns, and status changed without the status in the WHERE
    for st in ctx.statements():
        sql = st.get("sql") or ""
        if st.get("statement") != "update":
            continue
        s = ctx.src(st["file"])
        if s is None:
            continue
        m = SQL_SET_ABS.search(sql)
        sets = m.group("set") if m else ""
        where = sql[m.end():] if m else ""
        cols = re.findall(rf"\b({QTY_COL})\s*=\s*(?!\s*\1\b)([^,]+)", sets, re.I)
        abs_cols = [c for c, v in cols if not re.search(rf"\b{re.escape(c)}\b\s*[+-]", v)]
        body = s.body(int(st["line"]))[0]
        if abs_cols and not re.search("|".join(re.escape(c) for c in abs_cols), where, re.I) and not _has_guard(body):
            out.append(place("lost_update", s, int(st["line"]), [f"UPDATE sets {', '.join(abs_cols)} to an absolute value: {sql[:200]}"]))
            continue
        if re.search(r"\bstatus\b\s*=", sets, re.I) and not re.search(r"\bstatus\b", where, re.I) \
                and re.search(r"(?i)status\s*(?:===?|!==?|\bin\b|\bnot\b|==)", body) and not _has_guard(body):
            out.append(place("lost_update", s, int(st["line"]), [f"status changed, the status checked earlier in the function is not in the WHERE: {sql[:200]}"]))
    return out
