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

import ast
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


def _python_write(s, n, end):
    """Only the write arguments. A filter's key or a later response isn't written back."""
    code = s.span(n, min(n + 14, end), "code")
    first = code.partition("\n")[0]
    match = UPD.search(first) or SAVE.search(first)
    if not match:
        return ""
    depth = 1
    for i in range(match.end(), len(code)):
        depth += (code[i] == "(") - (code[i] == ")")
        if not depth:
            return code[match.end():i]
    return code[match.end():]


def _saved_counter(block, s):
    """Follow row.field + delta through a local and back to a save in the same block."""
    from .misc import _strings

    loaded = set()
    candidate = None
    stored = False
    for st in block:
        match st:
            case ast.Assign([ast.Name(name)], value):
                candidate = None
                loaded.discard(name)
                if LOAD_PY.match(s.line(st.lineno)):
                    loaded.add(name)
                match value:
                    case ast.BinOp(ast.Attribute(ast.Name(row), field), ast.Add() | ast.Sub(), _) if row in loaded:
                        candidate = (name, row, field, st.lineno)
                        stored = False
            case ast.Assign([ast.Attribute(ast.Name(obj), attr)], value) if candidate:
                local, row, field, _ = candidate
                if (obj, attr) == (row, field):
                    stored = isinstance(value, ast.Name) and value.id == local
            case ast.Expr(ast.Call(ast.Attribute(ast.Name(obj), "save"), [], kwargs)) if candidate and stored:
                local, row, field, n = candidate
                if row == obj and any(kw.arg == "update_fields" and field in _strings(kw.value) for kw in kwargs):
                    yield n, f"{row}.{field} changed via {local} and saved at line {st.lineno}"
                candidate = None
            case _:
                candidate = None


def _indirect_counters(s):
    """A lock protecting an earlier timer or queue need not cover the database work."""
    if "update_fields" not in s.text:
        return {}
    try:
        tree = ast.parse(s.text)
    except (SyntaxError, ValueError, RecursionError):
        return {}
    locked = set()
    counters = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.With, ast.AsyncWith)) and LOCK.search(s.line(node.lineno)):
            locked.update(range(node.lineno, node.end_lineno + 1))
        block = getattr(node, "body", None)
        if isinstance(block, list):
            counters.update(_saved_counter(block, s))
    # Keep other guard signals, e.g. select_for_update or a version check.
    result = {}
    for n, fact in counters.items():
        f = s.func_at(n)
        if f and n not in locked:
            lines = range(f["start"], f["end"] + 1)
            if not any(LOCK.search(s.span(k, k)) for k in lines if k not in locked):
                result[n] = fact
    return result


def _version_increment(s, lines, body):
    """An increment is not a version predicate. Require a loaded row and its own save."""
    if s.lang != "python" or ".version" not in body:
        return
    loaded = set()
    for n in lines:
        line = s.line(n)
        load = LOAD_PY.match(line)
        if load:
            loaded.add(load[1])
        inc = re.fullmatch(r"(\s*)(\w+)\.version\s*\+=\s*1\s*", line)
        if not inc or inc[2] not in loaded or n + 1 not in lines:
            continue
        if s.line(n + 1).rstrip() != f"{inc[1]}{inc[2]}.save()":
            continue
        # Keep locks and comparisons, including writes filtered on the prior version.
        # A later audit/event may legitimately include the new version.
        prior = s.span(lines[0], n - 1, "code")
        if not LOCK.search(prior):
            return place("lost_update", s, n, [f"{inc[2]}.version incremented in memory then saved without a version check"])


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
        if s.lang == "python":
            stmt = _python_write(s, n, f["end"])
        elif s.lang == "go":
            stmt = " ".join(s.lines[n - 1:min(n + 20, f["end"])])
            stmt = stmt[:stmt.find("})") + 2] if "})" in stmt else stmt
        else:
            stmt = " ".join(s.line(k) for k in lines if n <= k <= n + 14).split(";")[0]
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
        if WHERE_ID.search(ln if s.lang == "python" else stmt):
            checked = [v for v, at in reads.items() if at < n and any(
                re.search(rf"(?:\bif\b|\?)[^\n]*\b{re.escape(v)}\.(?!id\b)\w+|\b{re.escape(v)}\.(?!id\b)\w+[^\n]*\?", s.line(k))
                or re.search(rf"=\s*{re.escape(v)}\.(?!id\b)\w+\s*;?\s*$", s.line(k)) for k in lines if at < k < n)]
            prior = "".join(s.span(k, k) for k in lines if k < n)
            status_read = re.search(r"(?i)status\s*(?::\s*['\"\w]|===?|!==?|==|\bin\b)", prior)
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


def _aggregate_keys(expr):
    """Named summaries read through a related manager on this instance."""
    if not (isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute) and expr.func.attr == "aggregate"):
        return set()
    relation = expr.func.value
    if not (isinstance(relation, ast.Attribute) and isinstance(relation.value, ast.Name) and relation.value.id == "self"):
        return set()
    return {kw.arg for kw in expr.keywords if kw.arg and isinstance(kw.value, ast.Call)
            and isinstance(kw.value.func, ast.Name) and kw.value.func.id in {"Sum", "Count", "Avg"}}


def _from_snapshot(expr, snapshots):
    if isinstance(expr, ast.BoolOp) and isinstance(expr.op, ast.Or):
        expr = expr.values[0]
    if isinstance(expr, ast.Subscript):
        obj, key = expr.value, expr.slice
    elif (isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute)
          and expr.func.attr == "get" and expr.args):
        obj, key = expr.func.value, expr.args[0]
    else:
        return False
    return (isinstance(obj, ast.Name) and isinstance(key, ast.Constant)
            and key.value in snapshots.get(obj.id, ()))


def _model_counters(s):
    """A Django model's own counter. Require a declared field and a save that includes it."""
    from .misc import _classes, _strings

    if "self.save(" not in s.text:
        return
    for _, cls in _classes([s], "django.db"):
        fields = {name.id for st in cls.body if isinstance(st, ast.Assign) and isinstance(st.value, ast.Call)
                  and isinstance(st.value.func, ast.Attribute) and st.value.func.attr.endswith("Field")
                  for name in st.targets if isinstance(name, ast.Name)}
        for method in cls.body:
            if not fields or not isinstance(method, ast.FunctionDef) or LOCK.search(s.span(method.lineno, method.end_lineno)):
                continue
            pending, snapshots = {}, {}
            for st in method.body:
                if isinstance(st, (ast.Return, ast.Raise)):
                    break
                if isinstance(st, ast.Assign):
                    for target in st.targets:
                        if isinstance(target, ast.Name):
                            snapshots[target.id] = _aggregate_keys(st.value)
                        if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and target.value.id == "self":
                            pending.pop(target.attr, None)
                            if target.attr in fields and _from_snapshot(st.value, snapshots):
                                pending[target.attr] = (st.lineno, True)
                elif not isinstance(st, (ast.Expr, ast.AugAssign)):
                    # Do not carry a snapshot through branches that could have replaced it.
                    snapshots.clear()
                    pending = {key: val for key, val in pending.items() if not val[1]}
                if isinstance(st, ast.AugAssign) and isinstance(st.op, (ast.Add, ast.Sub)) and isinstance(st.target, ast.Attribute):
                    if isinstance(st.target.value, ast.Name) and st.target.value.id == "self" and st.target.attr in fields:
                        pending[st.target.attr] = (st.lineno, False)
                if not pending or not isinstance(st, ast.Expr) or not isinstance(st.value, ast.Call):
                    continue
                call = st.value
                if not (isinstance(call.func, ast.Attribute) and call.func.attr == "save" and isinstance(call.func.value, ast.Name)
                        and call.func.value.id == "self" and not call.args):
                    continue
                update = next((kw.value for kw in call.keywords if kw.arg == "update_fields"), None)
                written = _strings(update) if update is not None else fields
                field = next((key for key in pending if key in written), None)
                if field:
                    line, aggregate = pending[field]
                    how = "copied from a related aggregate" if aggregate else "changed in memory"
                    yield place("lost_update", s, line, [f"self.{field} {how} and saved at line {st.lineno}"])
                    break


def find(ctx) -> list[dict]:
    out = []
    for s in ctx.sources(("python", "go", "typescript", "java", "kotlin")):
        if s.lang == "python":
            out.extend(_model_counters(s))
        rel_rx = {"python": REL_PY, "go": REL_GO}.get(s.lang, REL_TS)
        # Python factories often define sibling handlers with identical local names.
        # Give each line to its innermost function, keeping its original line number.
        owners = {}
        indirect = _indirect_counters(s) if s.lang == "python" else {}
        if s.lang == "python":
            for f in sorted(s.funcs, key=lambda f: f["start"]):
                for n in range(f["start"], f["end"] + 1):
                    owners[n] = f
        for f in s.funcs:
            if f["end"] - f["start"] > 300:
                continue
            lines = [n for n in range(f["start"], f["end"] + 1) if owners.get(n, f) is f]
            body = (s.span(f["start"], f["end"]) if len(lines) == f["end"] - f["start"] + 1
                    else "".join(s.span(n, n) for n in lines))
            got = _version_increment(s, lines, body) if LOCK.search(body) else _in_function(s, f, lines, rel_rx)
            if not got and indirect:
                got = next((place("lost_update", s, n, [indirect[n]]) for n in lines if n in indirect), None)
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
