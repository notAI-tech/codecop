"""An id list sent with one bound value per id, built from a read with no limit: where it is, which driver sends it.

Sites (read from the code, one function):
  Python  `<col>.in_(X)` / `not_in` (SQLAlchemy) and `<field>__in=X` (Tortoise), where X is `<query>.values_list(...)`
          awaited, or a comprehension over the rows of an awaited read (`.all()`, `.scalars()`, `.fetch()`); or the ids of
          the batch the same function writes (`add_all`, `bulk_create`): its size is the caller's batch.
  TS/JS   Drizzle `inArray(col, X)` / `notInArray`, where X is `rows.map(...)` (inline or one assignment up, through
          `new Set`) and `rows` is an awaited `select` / `query.<t>.findMany` with no `limit`.
Not a site: a list from a constant, a parameter (other than a write batch) or a page; a read with a limit, `first()`,
`take` or a slice; a subquery (`inArray(col, db.select(...))`); `= ANY(...)`; a chunked loop.

The driver comes from the repository's manifests and its Drizzle adapter imports; its ceiling from rules/bindlimits.toml.
"""

from __future__ import annotations

import ast
import json
import re
from collections import deque
from pathlib import Path

from ... import pywalk

try:
    import tomllib
except ImportError:         # pragma: no cover
    import tomli as tomllib  # type: ignore

RULES = Path(__file__).resolve().parent.parent.parent / "rules" / "bindlimits.toml"
LIMITED = re.compile(r"\.limit\s*\(|\blimit\s*:|\.first\s*\(|\.one\s*\(|\.one_or_none\s*\(|\.scalar\s*\(|\.get\s*\(|\.offset\s*\(|"
                     r"\btake\s*:|\.findFirst|\.findUnique|\bLIMIT\b|fetchmany|fetchone|\.paginate|\[\s*:\s*\w+\s*\]|\[\s*\d*\s*:\s*\d+\s*\]|"
                     r"\.slice\s*\(")
READ_PY = re.compile(r"\.(execute|scalars|all|fetch|fetchall|filter|values_list|values|select|query|exclude|order_by)\s*\(")
WRITE_BATCH = re.compile(r"\.(add_all|bulk_create|bulk_save_objects|bulk_insert_mappings|insert)\s*\(")
MAX_FILE_BYTES = 400_000


def table() -> list[dict]:
    """The driver rows of rules/bindlimits.toml."""
    return list(tomllib.loads(RULES.read_text()).get("driver") or [])


def row(driver_id: str) -> dict | None:
    return next((r for r in table() if r.get("id") == driver_id), None)


# --- which driver -------------------------------------------------------------------------------------------------------

def _read(p: Path, limit: int = MAX_FILE_BYTES) -> str:
    try:
        if p.stat().st_size > limit:
            return ""
        return p.read_text(errors="replace")
    except OSError:
        return ""


def _manifests(root: Path, names: tuple[str, ...]) -> list[Path]:
    out = []
    for name in names:
        out += [p for p in [root / name, *root.glob(f"*/{name}"), *root.glob(f"*/*/{name}")]
                if p.is_file() and "node_modules" not in p.parts][:20]
    return out


def python_deps(root: Path) -> str:
    """The text of the Python manifests and lockfiles, lower case (names only matter)."""
    return "\n".join(_read(p) for p in _manifests(Path(root), ("requirements.txt", "requirements-prod.txt", "pyproject.toml",
                                                                "uv.lock", "poetry.lock", "Pipfile", "setup.py", "setup.cfg"))).lower()


def node_deps(root: Path) -> dict[str, str]:
    """{package: version range} over the package.json files."""
    out: dict[str, str] = {}
    for p in _manifests(Path(root), ("package.json",)):
        try:
            doc = json.loads(_read(p))
        except ValueError:
            continue
        for sec in ("dependencies", "devDependencies"):
            for k, v in (doc.get(sec) or {}).items():
                if isinstance(v, str):
                    out.setdefault(k, v)
    return out


def _has(deps: str, name: str) -> bool:
    return re.search(rf"(?m)(^|[\s\"'=\[,])({re.escape(name)})(\[[^\]]*\])?\s*([=<>~!^;,\"'\]\s]|$)", deps) is not None


def python_driver(root: Path, library: str, code: str = "") -> str:
    """The driver row id a Python statement of `library` goes through: from the engine URL in the code and the
    manifests. "" when not known."""
    deps = python_deps(root)
    if library == "tortoise":       # Tortoise reaches PostgreSQL through asyncpg (its psycopg backend is named in the URL)
        return "tortoise_asyncpg" if "asyncpg" in deps and "psycopg://" not in code else ""
    urls = set(re.findall(r"postgres(?:ql)?\+(\w+)", code))
    if len(urls) == 1:
        return {"asyncpg": "sqlalchemy_asyncpg", "psycopg2": "psycopg2", "psycopg": "sqlalchemy_psycopg"}.get(urls.pop(), "")
    a = _has(deps, "asyncpg")
    p3 = _has(deps, "psycopg") or _has(deps, "psycopg-binary")
    p2 = _has(deps, "psycopg2") or _has(deps, "psycopg2-binary")
    if [a, p3, p2].count(True) != 1:
        return ""
    return "sqlalchemy_asyncpg" if a else "sqlalchemy_psycopg" if p3 else "psycopg2"


DRIZZLE_ADAPTERS = {"neon-http": "drizzle_neon_http", "node-postgres": "drizzle_node_postgres", "postgres-js": "drizzle_postgres_js",
                    "better-sqlite3": "better_sqlite3", "libsql": "libsql", "neon-serverless": "", "pglite": "", "d1": "",
                    "mysql2": "", "planetscale-serverless": "", "vercel-postgres": "", "aws-data-api/pg": ""}


TEST_PATH = re.compile(r"(^|/)(tests?|__tests__|spec|e2e|fixtures?)/|[._-](test|spec)\.[jt]sx?$|(^|/)test_[^/]*\.py$|_test\.py$|conftest\.py$")


def drizzle_driver(root: Path, files: list[str]) -> tuple[str, list[str]]:
    """(the driver row id, every Drizzle adapter the application imports): from `drizzle-orm/<adapter>` imports. Of
    several adapters, the one the program can run when it is the only such one (the others are named in the finding)."""
    seen = []
    for f in files:
        if TEST_PATH.search(f):
            continue
        text = _read(Path(root) / f)
        for m in re.finditer(r"""['"]drizzle-orm/([\w\-/]+?)(?:/migrator)?['"]""", text):
            a = m.group(1)
            if a in DRIZZLE_ADAPTERS and a not in seen:
                seen.append(a)
    ids = {DRIZZLE_ADAPTERS[a] for a in seen if DRIZZLE_ADAPTERS[a] and (row(DRIZZLE_ADAPTERS[a]) or {}).get("program")}
    return (ids.pop() if len(ids) == 1 else ""), seen


# --- Python sites -------------------------------------------------------------------------------------------------------

def _src(text: str, node) -> str:
    return (ast.get_source_segment(text, node) or "").strip()


def _unwrap(node):
    """list(X), set(X), tuple(X), sorted(X) -> X."""
    while isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("list", "set", "tuple", "sorted") \
            and len(node.args) == 1:
        node = node.args[0]
    return node


def _base_name(node) -> str:
    """The name a call chain starts from: `result.scalars().all()` -> result."""
    while True:
        if isinstance(node, ast.Await):
            node = node.value
        elif isinstance(node, ast.Call):
            node = node.func
        elif isinstance(node, ast.Attribute):
            node = node.value
        elif isinstance(node, ast.Subscript):
            node = node.value
        else:
            return node.id if isinstance(node, ast.Name) else ""


class _Fn:
    def __init__(self, text: str, fn):
        self.text, self.fn = text, fn
        self.params = {a.arg for a in fn.args.args + fn.args.kwonlyargs + fn.args.posonlyargs}
        self.assigns: list[tuple[int, str, object]] = []
        # the line span of the innermost `if` around each assignment: a filter added in a branch the use is not in
        # (`if not admin: query = query.filter(user_id=...)`) is optional, so it never decides how far the read reaches
        self.branch: dict[int, tuple[int, int]] = {}
        ifs = [n for n in ast.walk(fn) if isinstance(n, ast.If)]
        for n in ast.walk(fn):
            if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
                self.assigns.append((n.lineno, n.targets[0].id, n.value))
            elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and n.value is not None:
                self.assigns.append((n.lineno, n.target.id, n.value))
            else:
                continue
            inner = [i for i in ifs if i.lineno < n.lineno <= (i.end_lineno or i.lineno)]
            if inner:
                i = max(inner, key=lambda x: x.lineno)
                self.branch[id(n.value)] = (i.lineno, i.end_lineno or i.lineno)
        self.body = _src(text, fn)
        self.optional: set[int] = set()

    def value(self, name: str, before: int):
        got = [(ln, v) for ln, nm, v in self.assigns if nm == name and ln < before]
        return max(got, key=lambda x: x[0]) if got else (None, None)

    def chain(self, node, line: int, depth: int = 0) -> list:
        """The read and the statement or query it names, two hops up (`stmt`, `query`, `result`); an assignment in a branch
        the use is not in goes to `optional`."""
        out = [node]
        if depth >= 3:
            return out
        # the name the chain starts from, and the names it is given (`session.execute(stmt)`)
        names = [_base_name(node)] + [n.id for n in ast.walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)]
        seen = set()
        for base in names:
            if not base or base in seen or base in self.params or base == "self":
                continue
            seen.add(base)
            ln, v = self.value(base, line)
            if v is not None:
                span = self.branch.get(id(v))
                if span and not span[0] <= line <= span[1]:
                    self.optional.add(id(v))
                out = self.chain(v, ln, depth + 1) + out
        return out


# --- how far the read reaches: the whole table, a tenant, a set of ids, or one parent's rows ---------------------------------
# A read keyed to one parent row (a user, a run, an order) returns that parent's children: a size the business bounds,
# which the rule does not judge. A tenant key (the tenant or workspace a request is scoped to) or no key at all grows with
# the stored data.
SCOPE_KEY = re.compile(r"^(company|org|organi[sz]ation|tenant|workspace|account|team|project|store|shop|business|merchant|"
                       r"school|club|household|space|realm|instance)(_?id)?$", re.I)
LOOKUPS = {"in", "gte", "gt", "lte", "lt", "isnull", "contains", "icontains", "startswith", "istartswith", "endswith", "range", "not",
           "not_in", "search", "year", "month", "day", "date", "iexact", "exact"}


def _snake(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])([A-Z])", r"_\1", name).lower()


def _constant(v: str) -> bool:
    v = v.strip()
    return bool(re.fullmatch(r"""(['"]).*\1|-?\d+(\.\d+)?|True|False|None|null|true|false|undefined""", v)) \
        or bool(re.search(r"\.value$", v)) or bool(re.fullmatch(r"(\w+\.)*[A-Z][A-Z0-9_]+", v))


def one_parent(keys: list[tuple[str, str]]) -> str:
    """The column of an equality that keys the read to one parent row (not a tenant), or "": `user=user`, `run_id=run.id`."""
    for key, value in keys:
        parts = [x for x in _snake(key).split("__") if x]
        if not parts:
            continue
        if parts[-1] in LOOKUPS and parts[-1] not in ("exact", "iexact"):
            continue
        col = parts[-2] if parts[-1] in ("exact", "iexact") and len(parts) > 1 else parts[-1]
        if SCOPE_KEY.match(col) or _constant(value):
            continue
        v = value.strip()
        if col == "id" or col.endswith("_id") or (re.fullmatch(r"[\w.]+", v) and col in _snake(v)):    # user=current_user
            return col
    return ""


def _py_keys(text: str, nodes: list, optional: set | None = None) -> tuple[list[tuple[str, str]], bool]:
    """(equality keys of the read, whether it is filtered by a set of ids on its primary key); `optional` nodes (a filter
    added in a branch) are left out."""
    keys, pk_set = [], False
    for top in nodes:
        if optional and id(top) in optional:
            continue
        for n in ast.walk(top):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute):
                if n.func.attr in ("filter", "exclude", "filter_by", "get_or_none", "get"):
                    for k in n.keywords:
                        if k.arg:
                            keys.append((k.arg, _src(text, k.value)))
                            if k.arg in ("id__in", "pk__in"):
                                pk_set = True
                if n.func.attr == "in_" and isinstance(n.func.value, ast.Attribute) and n.func.value.attr == "id":
                    pk_set = True
            elif isinstance(n, ast.Compare) and len(n.ops) == 1 and isinstance(n.ops[0], ast.Eq) and isinstance(n.left, ast.Attribute):
                keys.append((n.left.attr, _src(text, n.comparators[0])))
    return keys, pk_set


def _ts_keys(read: str) -> tuple[list[tuple[str, str]], bool]:
    keys = [(m.group(1), m.group(2)) for m in re.finditer(r"\beq\(\s*[\w.$]+?\.(\w+)\s*,\s*([^(),]*(?:\([^()]*\))?)\s*\)", read)]
    return keys, bool(re.search(r"\binArray\(\s*[\w.]+\.id\s*,", read))


def _scoped(origin: dict, keys: list, pk_set: bool) -> dict:
    """The origin with `aside` set when the read is not one that grows with stored data: one parent's rows, or a set of ids
    on the primary key (its size is that other list's)."""
    one = one_parent(keys)
    if one:
        origin["aside"] = f"the rows of one {one.removesuffix('_id') or one}"
    elif pk_set:
        origin["aside"] = "a set of ids on the primary key (its size is another list's)"
    origin["keys"] = [k for k, _ in keys][:8]
    return origin


def _origin(fn: _Fn, arg, line: int, depth: int = 0) -> dict | None:
    """Where the list comes from: {kind: read | write_batch, line, code} or None (a parameter, a constant, a bounded read)."""
    node = _unwrap(arg)
    if isinstance(node, ast.Name) and depth < 3:
        if node.id in fn.params:
            return None
        ln, v = fn.value(node.id, line)
        if v is None:
            return None
        got = _origin(fn, v, ln, depth + 1)
        return {**got, "list_line": ln, "list_code": _src(fn.text, v)[:200]} if got and "list_line" not in got else got
    if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
        it = _unwrap(node.generators[0].iter)
        if isinstance(it, ast.Name) and it.id in fn.params:
            return {"kind": "write_batch", "line": line, "code": _src(fn.text, node)[:200], "param": it.id} \
                if WRITE_BATCH.search(fn.body) else None
        if isinstance(it, ast.Name):
            ln, v = fn.value(it.id, line)
            if v is None:
                return None
            read, rline = v, ln
        else:
            read, rline = it, line
        nodes = fn.chain(read, rline)
        text = " ".join(_src(fn.text, n) for n in nodes)
        ran = any(isinstance(x, ast.Await) for n in nodes for x in ast.walk(n)) or re.search(r"\.(execute|scalars|fetchall)\s*\(", text)
        if not ran or not READ_PY.search(text) or LIMITED.search(text):
            return None
        got = _scoped({"kind": "read", "line": rline, "code": _src(fn.text, read)[:300], "chain": text[:600]}, *_py_keys(fn.text, nodes, fn.optional))
        # kept only where the code compares to one value (`if n.data["request_id"] == rid`): one parent's rows
        if not got.get("aside") and any(isinstance(c, ast.Compare) and any(isinstance(op, ast.Eq) for op in c.ops)
                                         for g in node.generators for cond in g.ifs for c in ast.walk(cond)):
            got["aside"] = "the rows of one value the code compares to"
        # a set of another table's key (`{r.run_id for r in rows}`): as many as the distinct parents, not the rows
        elt = node.elt
        if not got.get("aside") and (isinstance(node, ast.SetComp) or isinstance(arg, ast.Call) and getattr(arg.func, "id", "") == "set") \
                and isinstance(elt, ast.Attribute) and elt.attr.endswith("_id"):
            got["aside"] = f"the distinct {elt.attr.removesuffix('_id')}s of the rows (fewer than the rows)"
        return got
    if isinstance(node, ast.Await) and isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Attribute) \
            and node.value.func.attr in ("values_list", "values"):
        nodes = fn.chain(node, line)
        text = " ".join(_src(fn.text, n) for n in nodes)
        if LIMITED.search(text):
            return None
        return _scoped({"kind": "read", "line": line, "code": _src(fn.text, node)[:300], "chain": text[:600],
                        "query": _src(fn.text, node.value.func.value)[:200]}, *_py_keys(fn.text, nodes, fn.optional))
    return None


def _others_sqlalchemy(text: str, fn, call) -> int:
    """Other values of the `.where(...)` the IN list is in: each comparison or IN list beside it binds one value at least."""
    for n in ast.walk(fn):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in ("where", "filter") \
                and any(c is call for a in n.args for c in ast.walk(a)):
            return sum(1 for a in n.args for c in ast.walk(a) if isinstance(c, ast.Compare)) + \
                sum(1 for a in n.args for c in ast.walk(a) if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
                    and c.func.attr in ("in_", "not_in", "notin_", "like", "ilike") and c is not call)
    return 0


def _own_calls(fn):
    """Visit each function once in ast.walk order. Nested defs get their own analysis."""
    pending = deque([fn])
    while pending:
        node = pending.popleft()
        if node is not fn and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if isinstance(node, ast.Call):
            yield node
        pending.extend(ast.iter_child_nodes(node))


def python_sites(root: Path, files: list[str]) -> list[dict]:
    deps = python_deps(Path(root))
    tortoise = _has(deps, "tortoise-orm") and not _has(deps, "django")
    out = []
    for f in files:
        text = "" if TEST_PATH.search(f) else _read(Path(root) / f)
        if not text or not re.search(r"\.(in_|not_in|notin_)\(|__in\s*=", text):
            continue
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            continue
        for fnode in (n for n in pywalk.statements(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
            fn = None
            for call in _own_calls(fnode):
                arg, lib, others = None, "", 0
                if isinstance(call.func, ast.Attribute) and call.func.attr in ("in_", "not_in", "notin_") and len(call.args) == 1:
                    arg, lib = call.args[0], "sqlalchemy"
                elif tortoise:
                    kw = next((k for k in call.keywords if k.arg and k.arg.endswith("__in")), None)
                    if kw is not None:
                        arg, lib = kw.value, "tortoise"
                        others = sum(1 for k in call.keywords if k is not kw and k.arg and not k.arg.endswith("__isnull")) + len(call.args)
                if arg is None:
                    continue
                fn = fn or _Fn(text, fnode)
                got = _origin(fn, arg, call.lineno)
                if not got:
                    continue
                if lib == "sqlalchemy":
                    others = _others_sqlalchemy(text, fnode, call)
                out.append({"file": f, "line": call.lineno, "language": "python", "symbol": fnode.name, "library": lib,
                            "in_code": _src(text, call)[:300], "list_code": _src(text, arg)[:200], "origin": got, "others": others,
                            "text": _src(text, call)[:300]})
    return out


# --- TypeScript / JavaScript sites ---------------------------------------------------------------------------------------

def _balanced(text: str, i: int, close: str = ")") -> int:
    """The index just past the bracket that closes the one opened before `i`."""
    depth, pairs, q = 1, {"(": ")", "[": "]", "{": "}"}, None
    stack = [close]
    while i < len(text) and stack:
        ch = text[i]
        if q:
            if ch == "\\":
                i += 2
                continue
            if ch == q:
                q = None
        elif ch in "'\"`":
            q = ch
        elif ch in pairs:
            stack.append(pairs[ch])
        elif stack and ch == stack[-1]:
            stack.pop()
        i += 1
    return i if not stack and depth else -1


def _args(text: str, start: int) -> list[str]:
    """The top-level arguments of the call whose `(` is just before `start`."""
    end = _balanced(text, start)
    if end < 0:
        return []
    body, out, depth, cur, q = text[start:end - 1], [], 0, "", None
    for ch in body:
        if q:
            cur += ch
            if ch == q:
                q = None
            continue
        if ch in "'\"`":
            q = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == "," and depth == 0:
            out.append(cur.strip())
            cur = ""
        else:
            cur += ch
    if cur.strip():
        out.append(cur.strip())
    return out


def _statement(text: str, i: int) -> str:
    """The expression from `i` to its end: a `;` at depth 0, or a line end at depth 0 not followed by `.`/`?.` on the next."""
    depth, q, j = 0, None, i
    while j < len(text):
        ch = text[j]
        if q:
            if ch == "\\":
                j += 2
                continue
            if ch == q:
                q = None
        elif ch in "'\"`":
            q = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
            if depth < 0:
                break
        elif depth == 0 and ch == ";":
            break
        elif depth == 0 and ch == "\n" and not re.match(r"\s*(\.|\?\.)", text[j + 1:j + 200]):
            break
        j += 1
    return text[i:j]


def _assignment(text: str, name: str, before: int, window: int = 6000) -> tuple[int, str] | None:
    """The last `const|let|var <name> = <expr>` before `before` (inside the window): (offset of expr, expr)."""
    lo = max(0, before - window)
    got = None
    for m in re.finditer(rf"\b(?:const|let|var)\s+{re.escape(name)}\s*(?::[^=;\n]+)?=(?!=)\s*", text[lo:before]):
        got = m
    if not got:
        return None
    at = lo + got.end()
    return at, _statement(text, at)


FN_START = re.compile(r"(?m)^[ \t]*(?:export\s+)?(?:default\s+)?(?:(?:public|private|protected|static|async|function|const|let)\s+)*"
                      r"(\w+)\s*(?:=\s*(?:async\s*)?)?(?:<[^>\n]*>)?\s*\((?:[^()]|\([^()]*\))*\)\s*(?::\s*[^{;=]+)?(?:=>\s*)?\{")
SET_WRAP = re.compile(r"^(?:Array\.from\(\s*new\s+Set\(|\[\s*\.\.\.\s*new\s+Set\()\s*(.*?)\s*\)\s*[\)\]]\s*$", re.S)
MAP_OF = re.compile(r"^(\w+)\s*\??\.\s*(?:map|flatMap)\s*\(", re.S)


def _ts_rows(text: str, expr: str, at: int, depth: int = 0) -> tuple[str, int, str] | None:
    """(the rows variable a list expression maps, where, the other table's key when the list is a `new Set` of it):
    `rows.map(...)`, through `new Set(...)` and one assignment."""
    expr = re.sub(r"\s+as\s+[\w\[\]<>., ]+$", "", expr.strip())
    expr = re.sub(r"\.filter\(\s*Boolean\s*\)\s*$", "", expr)
    m = SET_WRAP.match(expr)
    if m:
        expr = m.group(1)
    fk = ""
    if m:       # a set of another table's key (`new Set(rows.map((r) => r.caseId))`): as many as the distinct parents
        k = re.search(r"\.(\w+?)(?:Id|_id)\b", expr)
        fk = _snake(k.group(1)) if k else ""
    m = MAP_OF.match(expr)
    if m:
        return m.group(1), at, fk
    if re.fullmatch(r"\w+", expr) and depth < 2:
        got = _assignment(text, expr, at)
        if got:
            return _ts_rows(text, got[1], got[0], depth + 1)
    return None


def ts_sites(root: Path, files: list[str]) -> list[dict]:
    out = []
    for f in files:
        text = "" if TEST_PATH.search(f) else _read(Path(root) / f)
        if not text or "inArray" not in text:
            continue
        for m in re.finditer(r"\b(inArray|notInArray)\s*\(", text):
            args = _args(text, m.end())
            if len(args) != 2:
                continue
            arg = args[1]
            if re.search(r"\.\s*select\s*\(|\bsql\s*`", arg):     # a subquery: no id list is sent
                continue
            got = _ts_rows(text, arg, m.start())
            if not got:
                continue
            rows, at, fk = got
            ra = _assignment(text, rows, at)
            if not ra:
                continue
            read = ra[1]
            if not re.match(r"\s*await\b", read) or not re.search(r"\.\s*(select|selectDistinct|findMany|execute)\s*\(|\.query\.", read) \
                    or LIMITED.search(read):
                continue
            scope_text = read
            for sp in re.findall(r"\.\.\.(\w+)", read):     # and(...conditions): the array it spreads, one assignment up
                got_a = _assignment(text, sp, at)
                if got_a:
                    decl = len(text[text.rfind("\n", 0, got_a[0]) + 1:got_a[0]]) - len(text[text.rfind("\n", 0, got_a[0]) + 1:got_a[0]].lstrip())
                    # pushes at the declaration's own indentation always run; deeper ones sit in a branch (optional)
                    for pm in re.finditer(rf"(?m)^([ \t]*){re.escape(sp)}\.push\(([^;]*)\)", text[got_a[0]:at]):
                        if len(pm.group(1)) <= decl:
                            scope_text += " " + pm.group(2)
                    scope_text += " " + got_a[1]
            origin = _scoped({"kind": "read", "line": text.count("\n", 0, ra[0]) + 1, "code": read.strip()[:300], "rows": rows},
                             *_ts_keys(scope_text))
            if fk and not origin.get("aside"):
                origin["aside"] = f"the distinct {fk}s of the rows (fewer than the rows)"
            line = text.count("\n", 0, m.start()) + 1
            fn = None
            for fm in FN_START.finditer(text[:m.start()]):
                if fm.group(1) not in ("if", "for", "while", "switch", "catch", "return", "await", "function"):
                    fn = fm.group(1)
            where = text.rfind(".where(", 0, m.start())
            seg = ""
            if where >= 0:
                end = _balanced(text, where + len(".where("))
                if end > m.start():
                    seg = text[where:end]
            others = len(re.findall(r"\b(?:eq|ne|gt|gte|lt|lte|like|ilike|isNull)\s*\(", seg)) if seg else 0
            out.append({"file": f, "line": line, "language": "typescript", "symbol": fn or "", "library": "drizzle",
                        "in_code": text[m.start():m.end() + len(", ".join(args)) + 1][:300], "list_code": arg[:200],
                        "origin": origin,
                        "others": others, "text": text[m.start():m.end() + len(", ".join(args)) + 1][:300]})
    return out


def sites(root: Path, by_lang: dict, log=None) -> list[dict]:
    out: list[dict] = []
    py = list((by_lang or {}).get("python") or [])
    ts = list((by_lang or {}).get("typescript") or []) + list((by_lang or {}).get("javascript") or [])
    for name, fx, files in (("python", python_sites, py), ("typescript", ts_sites, ts)):
        try:
            got = fx(Path(root), files)
        except Exception as e:      # noqa: BLE001 -- one language must not lose the other
            if log:
                log(f"scale: {name} extraction stopped ({type(e).__name__}: {e})")
            continue
        if name == "typescript" and got:
            driver, adapters = drizzle_driver(Path(root), ts)
            for s in got:
                s["driver"], s["adapters"] = driver, adapters
        elif got:
            code = " ".join(m.group(0) for f in py[:5000] for m in re.finditer(r"postgres(?:ql)?\+\w+|psycopg://", _read(Path(root) / f)))
            for s in got:
                s["driver"] = python_driver(Path(root), s["library"], code)
        out += got
    return out
