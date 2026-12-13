"""Discovery of the resultset kind (Python `ast`, TypeScript text; nothing is imported or run): a read that brings every row
of its result into the process, and what the same function then does with the rows.

Fetch-all shapes: DB-API and aiosqlite `.fetchall()`; SQLAlchemy `.all()` on what `execute()` / `scalars()` / `mappings()` /
`unique()` / `query()` returns; Tortoise `await Model.all()` / `await Model.filter(...)`; asyncpg `await conn.fetch("SELECT
...")`; Prisma `findMany(` without `take`. A read whose statement already has a limit (`.limit(`, `LIMIT`, `.first(`, a
slice, `take:`) is not a site.

The use (`use`), read in the same function from the variable the rows are bound to, or the expression around the call:

  count   only `len(rows)` (as a value; a test against zero is the yes/no kind's)       -> a count in the database
  first   only `rows[0]` (with `if rows` tests)                                         -> LIMIT 1
  slice   only `rows[:n]` with a literal n                                              -> LIMIT n
  loop    one `for row in rows:` and nothing else, no `break`/`return` inside           -> a server-side cursor (streaming)
  filter  a comprehension with `if`, `filter(...)`, a loop that breaks or returns        -> a WHERE: not shown equal (risk)
  export  handed to json.dumps / a response / a CSV writer / a DataFrame                 -> the whole table in one response (risk)
  returned  `return rows` (or a list built from all of them): the caller's; a risk only when the function is an HTTP entry
  test / value  set aside (a yes/no test; the rows used as a whole)
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from ...discover.base import read_text

TRIGGER = re.compile(r"\.fetchall\(|\.all\(\)|\.fetch\(|findMany\(")
CHAIN_READS = re.compile(r"\bexecute\(|\.scalars\(|\.mappings\(|\.unique\(|\.query\(|\.exec_driver_sql\(")
BOUNDED = re.compile(r"\.limit\(|\bLIMIT\b|\.first\(|\.one\(|\.one_or_none\(|\.scalar\(|\.fetch\(\s*\d|\.slice\(|\.offset\(|\.paginate\(|"
                     r"\.get\(|\.get_or_none\(|\.count\(|\.exists\(|\[\s*\d*\s*:\s*\d+\s*\]|\.values_list\(", re.I)
EXPORT_CALLS = re.compile(r"(^|\.)(dumps|jsonify|JSONResponse|ORJSONResponse|Response|StreamingResponse|writerows|to_csv|to_json|DataFrame|"
                          r"from_records|make_response|send|write)$")
TORTOISE_ROOT = re.compile(r"^[A-Z]\w*$")
LOOP_IO = {"add", "add_all", "delete", "flush", "commit", "execute", "merge", "refresh", "update", "save", "append", "extend",
           "insert", "put", "send", "publish", "enqueue", "delay", "apply_async", "setdefault"}


def _chain_root(e) -> ast.AST:
    while isinstance(e, (ast.Call, ast.Attribute, ast.Subscript)):
        e = e.func if isinstance(e, ast.Call) else e.value
    return e


def _fetch_kind(node, assigned_from_execute: set[str]) -> str:
    """'' or the fetch-all shape of an expression (the Call, possibly inside an Await)."""
    awaited = isinstance(node, ast.Await)
    call = node.value if awaited else node
    if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
        return ""
    attr = call.func.attr
    recv = call.func.value
    text = ast.unparse(recv)
    if attr == "fetchall" and not call.args:
        return "fetchall"
    if attr == "all" and not call.args and not call.keywords:
        if CHAIN_READS.search(text) or (isinstance(recv, ast.Name) and recv.id in assigned_from_execute):
            return "sqlalchemy"
        root = _chain_root(recv)
        if awaited and isinstance(root, ast.Name) and TORTOISE_ROOT.match(root.id):
            return "tortoise"
        return ""
    if attr == "filter" and awaited:
        root = _chain_root(recv)
        if isinstance(root, ast.Name) and TORTOISE_ROOT.match(root.id) and root is recv:
            return "tortoise"
    if attr == "fetch" and awaited and call.args and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str) \
            and call.args[0].value.lstrip().upper().startswith("SELECT"):
        return "asyncpg"
    return ""


def _statement_text(call, fn, line: int) -> str:
    """The text the read's statement is built from: the chain, and the assignments in fn of a variable passed to execute()."""
    text = ast.unparse(call)
    names = {n.id for n in ast.walk(call) if isinstance(n, ast.Name)}
    for st in ast.walk(fn):
        if isinstance(st, (ast.Assign, ast.AnnAssign)) and getattr(st, "lineno", 0) <= line:
            tg = st.targets if isinstance(st, ast.Assign) else [st.target]
            if any(isinstance(t, ast.Name) and t.id in names for t in tg) and st.value is not None:
                text += "\n" + ast.unparse(st.value)
    return text


def _parents(fn) -> dict:
    out = {}
    for p in ast.walk(fn):
        for c in ast.iter_child_nodes(p):
            out[c] = p
    return out


def _use_of(expr, parents, fn) -> str:
    """The use of one occurrence (the fetch expression itself, or a Name load of the rows)."""
    p = parents.get(expr)
    if isinstance(p, ast.Call) and isinstance(p.func, ast.Name) and p.func.id == "len" and p.args and p.args[0] is expr:
        q = parents.get(p)
        if isinstance(q, ast.Compare) and q.left is p and len(q.ops) == 1 and isinstance(q.ops[0], (ast.Eq, ast.NotEq, ast.Gt, ast.LtE)) \
                and isinstance(q.comparators[0], ast.Constant) and q.comparators[0].value == 1:
            return "value"      # exactly one row expected: a second row matters, so LIMIT 1 would hide it
        if isinstance(q, ast.Compare) and all(isinstance(c, ast.Constant) and c.value in (0, 1) for c in q.comparators + [q.left] if c is not p):
            return "test"
        if isinstance(q, (ast.If, ast.While, ast.IfExp)) and getattr(q, "test", None) is p:
            return "test"
        return "count"
    if isinstance(p, ast.Subscript) and p.value is expr:
        s = p.slice
        if isinstance(s, ast.Constant) and s.value == 0:
            return "first"
        if isinstance(s, ast.Slice) and s.step is None and (s.lower is None or (isinstance(s.lower, ast.Constant) and s.lower.value == 0)) \
                and isinstance(s.upper, ast.Constant) and isinstance(s.upper.value, int):
            return f"slice:{s.upper.value}"
        return "value"
    if isinstance(p, (ast.If, ast.While, ast.IfExp)) and p.test is expr:
        return "test"
    if isinstance(p, ast.UnaryOp) and isinstance(p.op, ast.Not):
        return "test"
    if isinstance(p, ast.BoolOp):
        q = parents.get(p)
        if isinstance(q, (ast.If, ast.While, ast.IfExp)) and q.test is p:
            return "test"
    if isinstance(p, ast.For) and p.iter is expr:
        inner = [n for b in p.body for n in ast.walk(b)]
        if any(isinstance(n, (ast.Break, ast.Return)) for n in inner):
            return "filter"
        # a loop that changes the rows' objects, writes through the session, awaits per row or keeps every row: streaming
        # would hold the connection (or keep the rows anyway); not this kind's fix
        tnames = {x.id for x in ast.walk(p.target) if isinstance(x, ast.Name)}
        for x in inner:
            if isinstance(x, (ast.Await, ast.Subscript)) and (not isinstance(x, ast.Subscript) or isinstance(x.ctx, ast.Store)) or \
                    (isinstance(x, ast.Attribute) and isinstance(x.ctx, ast.Store) and isinstance(x.value, ast.Name) and x.value.id in tnames):
                return "loop_io"
            if isinstance(x, ast.Call) and isinstance(x.func, ast.Attribute) and x.func.attr in LOOP_IO:
                return "loop_io"
        return "loop"
    if isinstance(p, ast.comprehension) and p.iter is expr:
        comp = parents.get(p)
        if p.ifs:
            return "filter"
        q = parents.get(comp)
        if isinstance(q, ast.Return):
            return "returned"
        if isinstance(q, ast.Call) and isinstance(q.func, ast.Name) and q.func.id in ("sum", "max", "min", "any", "all", "len", "set", "dict"):
            return "loop"
        return "value"
    if isinstance(p, ast.Return):
        return "returned"
    if isinstance(p, ast.Call) and expr in p.args:
        name = ast.unparse(p.func)
        if name == "filter":
            return "filter"
        if name == "list" or name == "tuple":
            q = parents.get(p)
            return "returned" if isinstance(q, ast.Return) else "value"
        if EXPORT_CALLS.search(name):
            return "export"
    if isinstance(p, ast.keyword):
        q = parents.get(p)
        if isinstance(q, ast.Call) and EXPORT_CALLS.search(ast.unparse(q.func)):
            return "export"
    return "value"


def _pattern(uses: list[str]) -> str:
    real = [u for u in uses if u != "test"]
    if not real:
        return "test"
    kinds = {u.split(":")[0] for u in real}
    if "export" in kinds:
        return "export"
    if "filter" in kinds and kinds <= {"filter", "count"}:
        # two or more filters over the same rows split them (pending and running): every row is used
        return "value" if sum(1 for u in real if u == "filter") >= 2 else "filter"
    if kinds == {"count"}:
        return "count"
    if kinds == {"first"}:
        return "first"
    if kinds == {"slice"} and len(set(real)) == 1:
        return real[0]
    if kinds == {"loop"} and len(real) == 1:
        return "loop"
    if kinds == {"returned"}:
        return "returned"
    if "loop_io" in kinds:
        return "loop_io"
    return "value"


def python_sites(root: Path, files: list[str]) -> list[dict]:
    from ... import filecache
    out: list[dict] = []
    for rel in files:
        src = read_text(Path(root) / rel)
        if not src or not TRIGGER.search(src):
            continue
        out.extend(filecache.cached("resultset.py.file", rel, src, lambda rel=rel, src=src: _python_file(rel, src)))
    return out


def _python_file(rel: str, src: str) -> list[dict]:
    """The sites of one file, from its text alone."""
    out: list[dict] = []
    try:
        tree = ast.parse(src)
    except (SyntaxError, ValueError, RecursionError):
        return out
    lines = src.splitlines()
    cls_of = {}
    for c in ast.walk(tree):
        if isinstance(c, ast.ClassDef):
            for f in c.body:
                cls_of[f] = c.name
    for fn in (n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
        try:
            out.extend(_function(rel, fn, lines, cls_of.get(fn)))
        except RecursionError:
            continue
    return out


def _own(fn):
    stack = list(reversed(fn.body))
    while stack:
        n = stack.pop()
        yield n
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        stack.extend(reversed(list(ast.iter_child_nodes(n))))


def _function(rel, fn, lines, cls) -> list[dict]:
    parents = _parents(fn)
    from_execute = set()
    for n in _own(fn):
        if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
            v = n.value.value if isinstance(n.value, ast.Await) else n.value
            if isinstance(v, ast.Call) and isinstance(v.func, ast.Attribute) and v.func.attr in ("execute", "exec_driver_sql"):
                from_execute.add(n.targets[0].id)
    out = []
    for n in _own(fn):
        if not isinstance(n, (ast.Call, ast.Await)) or (isinstance(n, ast.Call) and isinstance(parents.get(n), ast.Await)):
            continue
        shape = _fetch_kind(n, from_execute)
        if not shape:
            continue
        call = n.value if isinstance(n, ast.Await) else n
        stmt = _statement_text(call, fn, n.lineno)
        bounded = bool(BOUNDED.search(stmt.replace(ast.unparse(call.func.value) + ".all()", "") if shape == "tortoise" else stmt))
        # the rows' variable, or the expression around the call
        p = parents.get(n)
        while isinstance(p, ast.Call) and isinstance(p.func, ast.Name) and p.func.id in ("list", "tuple") and len(p.args) == 1:
            n2, p = p, parents.get(p)
            n = n2
        var = None
        if isinstance(p, ast.Assign) and len(p.targets) == 1 and isinstance(p.targets[0], ast.Name):
            var = p.targets[0].id
        elif isinstance(p, ast.AnnAssign) and isinstance(p.target, ast.Name):
            var = p.target.id
        if var:
            target = p.targets[0] if isinstance(p, ast.Assign) else p.target
            later = sorted((x for x in _own(fn) if isinstance(x, ast.Name) and x.id == var and x is not target and x.lineno > p.lineno),
                           key=lambda x: (x.lineno, x.col_offset))
            uses = []
            for x in later:
                if isinstance(x.ctx, ast.Store):
                    break
                uses.append(_use_of(x, parents, fn))
        else:
            uses = [_use_of(n, parents, fn)]
        use = _pattern(uses) if uses else "unused"
        ln = call.lineno
        code = lines[ln - 1].strip()[:160] if 0 < ln <= len(lines) else ""
        sym = f"{cls}.{fn.name}" if cls else fn.name
        out.append({"file": rel, "line": ln, "end_line": getattr(call, "end_lineno", ln) or ln, "language": "python", "symbol": sym,
                    "function": fn.name, "in_function": True, "shape": shape, "use": use, "uses": uses[:12], "bounded": bounded,
                    "var": var or "", "code": code, "text": f"resultset:{shape}:{code}", "fn_line": fn.lineno,
                    "stmt": stmt[:600], "is_async": isinstance(fn, ast.AsyncFunctionDef)})
    return out


# --- TypeScript: Prisma findMany without take ---------------------------------------------------------------------------------

FIND_MANY = re.compile(r"\.(\w+)\.findMany\s*\(")


def ts_sites(root: Path, files: list[str]) -> list[dict]:
    """Prisma `findMany(` with no `take` in its argument: the use is read from the line (`.length` only: count; `[0]`: first),
    else `value` (set aside unless a rule says more)."""
    out = []
    for rel in files:
        if rel.endswith(".d.ts") or ".min." in rel:
            continue
        src = read_text(Path(root) / rel)
        if not src or "findMany" not in src:
            continue
        for m in FIND_MANY.finditer(src):
            i = m.end()
            depth, j = 1, i
            while j < len(src) and depth:
                depth += {"(": 1, ")": -1}.get(src[j], 0)
                j += 1
            arg = src[i:j - 1]
            if re.search(r"\b(?:take|limit)\s*:", arg) or (not arg.strip().startswith("{") and arg.strip()):
                continue
            ln = src.count("\n", 0, m.start()) + 1
            tail = src[j:j + 40]
            use = "count" if re.match(r"\s*\)?\s*\.length\b", tail) else "first" if re.match(r"\s*\)?\s*\[0\]", tail) else "value"
            line_text = src.splitlines()[ln - 1].strip()[:160]
            var = re.search(r"(?:const|let|var)\s+(\w+)\s*=\s*(?:await\s+)?[\w.]*$", src[src.rfind("\n", 0, m.start()) + 1:m.start()])
            if var and use == "value":
                after = src[j:j + 3000]
                refs = re.findall(rf"\b{re.escape(var.group(1))}\b(\.length|\[0\]|\.\w+|)", after)
                kinds = {"count" if r == ".length" else "first" if r == "[0]" else "value" for r in refs}
                use = kinds.pop() if len(kinds) == 1 and refs else "value"
            out.append({"file": rel, "line": ln, "end_line": ln, "language": "typescript", "symbol": "", "function": "",
                        "in_function": True, "shape": "prisma", "use": use, "uses": [use], "bounded": False, "var": var.group(1) if var else "",
                        "code": line_text, "text": f"resultset:prisma:{line_text}", "stmt": arg[:600], "model": m.group(1)})
    return out


def sites(root: Path, by_lang: dict, log=None) -> list[dict]:
    out: list[dict] = []
    from . import golang, java, node, rustlang     # the brace languages: one module each (braces.py reads the text)
    for lang, fx in (("python", python_sites), ("typescript", ts_sites), ("typescript", node.sites), ("go", golang.sites),
                     ("java", java.sites), ("rust", rustlang.sites)):
        try:
            out.extend(fx(Path(root), list((by_lang or {}).get(lang) or [])))
        except Exception as e:      # noqa: BLE001 -- one language must not lose the others
            if log:
                log(f"resultset: {lang} extraction stopped ({type(e).__name__}: {e})")
    return out
