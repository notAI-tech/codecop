"""Long work as one all-or-nothing unit: a loop over a set that grows, inside one transaction, under a stated time limit.

A site when all hold:
  - a loop of the inventory (`loop_context` of its call sites: per item, not over a literal or a constant) whose body
    reaches at least one write;
  - its set grows: a query with no LIMIT (the loop's driver), or rows read from an uploaded or parsed file (a CSV,
    a sheet, a form upload: the loop's function or one of its callers reads one);
  - one transaction holds the whole loop: it encloses the loop in the loop's function, or the call that reaches it in a
    caller, up to `max_call_depth` calls up (Python: `transaction.atomic`, `.begin()`, `.transaction()`, an atomic
    decorator, Django's ATOMIC_REQUESTS on a request path; TypeScript/JavaScript: `.$transaction(async ..)`,
    `.transaction(..)`);
  - a stated limit applies to the unit (limits.py): a Celery task on the call path, the request limit of a request
    path, the interactive transaction's own timeout, PostgreSQL `transaction_timeout`.
A unit with no stated limit is kept as a candidate (`limit: null`) and never measured or shown: only a limit makes the
size at which it fails a fact of the code. A row cap the code states (`MAX_ROWS = 50_000` in a file of the path, a cap
passed by keyword or a length check that refuses past a bound in a function of the path) is read, so the verifier can
drop a unit whose cap keeps it under the limit.

The rule reads names (a caller is found by the called function's name, in its own file or a file that names its
module), as loopcommit.py does; a name handed to other code as a value stops the walk there.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from . import limits as L

DEFAULTS = {"max_call_depth": 6, "max_units": 40}
FIXED_SOURCES = ("literal", "constant", "range", "fixed")
UPLOAD = re.compile(r"\bcsv\b|[A-Za-z_]*(?:Csv|CSV|_csv)[A-Za-z_]*\s*\(|openpyxl|xlrd|read_excel|read_csv|request\.FILES|UploadFile|formData\s*\(|multipart|\.xlsx\b|"
                    r"spreadsheet|\bndjson\b|\bjsonl\b|Papa\.parse", re.I)
WRITE = re.compile(r"^\s*(?:WITH\b.*?\)\s*)?(INSERT|UPDATE|DELETE|MERGE|UPSERT|REPLACE)\b", re.I | re.S)
CAP_NAME = re.compile(r"\b([A-Z0-9_]*MAX[A-Z0-9_]*(?:ROWS?|LINES|ITEMS|RECORDS|ENTRIES)|[A-Z][A-Z0-9_]*(?:ROWS?|LINES|ITEMS|RECORDS)_(?:LIMIT|CAP|MAX))\b")
_BOUND = r"([A-Z][A-Z0-9_]*|\d[\d_]*)\b"
CAP_KW = re.compile(r"[(,]\s*(max_(?:[a-z]+_)*?(?:rows?|lines|items|records|entries|count|results))\s*=\s*" + _BOUND)
LEN_GUARD = re.compile(r"(?:\blen\(\s*[\w.\[\]'\"]+\s*\)|\b[\w.]+\.length)\s*(?:>=?|<=)\s*" + _BOUND
                       + r"|\b([A-Z][A-Z0-9_]*|\d[\d_]*)\s*(?:<|>=)\s*(?:\blen\(|[\w.]+\.length\b)")
REFUSE = re.compile(r"\b(?:raise|throw|abort)\b|\w*(?:Error|Exception)\(")
PY_TX_WITH = re.compile(r"(?:^|\.)(?:atomic|begin|transaction|begin_nested)$")


def is_write(sql: str) -> bool:
    return bool(WRITE.search(sql or ""))


# --- loops and their statements -------------------------------------------------------------------------------------

def loops(inventory: dict) -> list[dict]:
    """The inventory's per-item loops with the statements they reach: [{loop, members: [{site_id, sql, ...}]}]."""
    by: dict[tuple, dict] = {}
    pg = bool((((inventory or {}).get("engine_evidence") or {}).get("postgres") or {}).get("driver"))
    for s in (inventory or {}).get("call_sites") or []:
        if not isinstance(s, dict) or s.get("is_test") or not s.get("sql"):
            continue
        for lp in s.get("loop_context") or []:
            if lp.get("kind") != "per-item" or lp.get("source") in FIXED_SOURCES or L.TEST_PATH.search(str(lp.get("file") or "")):
                continue
            key = (lp.get("file"), int(lp.get("line") or 0))
            u = by.setdefault(key, {"loop": {k: lp.get(k) for k in ("file", "line", "function", "form", "over", "source", "from", "driver")},
                                    "members": []})
            if all(m["site_id"] != s.get("id") for m in u["members"]):
                u["members"].append({"site_id": s.get("id"), "sql": s["sql"], "file": s.get("file"), "line": s.get("line"),
                                     "symbol": s.get("symbol"), "tables": s.get("tables") or [], "hop": int(lp.get("hop") or 0),
                                     "write": is_write(s["sql"]), "origins": s.get("origins") or [],
                                     "engine": "" if s.get("engine_basis") == "hint" and pg else s.get("engine") or ""})
    # the sandbox is PostgreSQL: a loop whose writes go to another engine is not measured here (an engine only guessed
    # from a hint counts as PostgreSQL when the repository carries a PostgreSQL driver)
    return [u for u in by.values() if any(m["write"] for m in u["members"])
            and all(m["engine"] in ("postgres", "") for m in u["members"] if m["write"])]


def _driver_sql(inventory: dict, lp: dict) -> list[str]:
    ids = set(((lp.get("driver") or {}).get("site_ids")) or [])
    return [str(s.get("sql") or "") for s in (inventory or {}).get("call_sites") or [] if isinstance(s, dict) and s.get("id") in ids]


def scoped(sql: str) -> bool:
    """The read is scoped to one owner or one given list: a top-level condition `col = <value>` or `col IN (<value>)`
    whose value comes from the code (one account's rows, one club's). Such a set grows with one owner, not with
    what is stored; the rule leaves it out ("a loop over one user's data")."""
    import sqlglot
    from sqlglot import exp
    from ..transaction.check_insert import values_named
    try:
        tree = sqlglot.parse_one(values_named(sql, {}), read="postgres")
    except Exception:       # noqa: BLE001 -- a text the parser refuses is not known to be scoped
        return False
    where = tree.args.get("where") if tree is not None else None
    if where is None:
        return False
    parts, todo = [], [where.this]
    while todo:
        n = todo.pop()
        if isinstance(n, exp.And):
            todo += [n.this, n.expression]
        elif isinstance(n, exp.Paren):
            todo.append(n.this)
        else:
            parts.append(n)
    for n in parts:
        if isinstance(n, exp.EQ) and any(isinstance(x, exp.Column) for x in (n.this, n.expression)) \
                and any(isinstance(x, exp.Placeholder) for x in (n.this, n.expression)):
            return True
        if isinstance(n, exp.In) and isinstance(n.this, exp.Column) and n.expressions and all(isinstance(x, exp.Placeholder) for x in n.expressions):
            return True
    return False


# --- Python: functions, calls and transaction blocks, by name ---------------------------------------------------------

class PyIndex:
    def __init__(self, root: Path, cache: dict):
        self.root = root
        self.fns: dict[str, list[dict]] = {}        # file -> [{name, start, end, tx: [(a, b, words)], atomic}]
        self.callers: dict[str, list[tuple]] = {}   # called name -> [(file, line)]
        self.text: dict[str, str] = {}
        for rel in L._files(root, cache):
            if not rel.endswith(".py"):
                continue
            text = L._read(root, rel)
            try:
                tree = ast.parse(text)
            except (SyntaxError, ValueError):
                continue
            self.text[rel] = text
            out, blocks = [], []
            methods = {id(b) for c in ast.walk(tree) if isinstance(c, ast.ClassDef) for b in c.body}
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    atomic = any(_dotted(d.func if isinstance(d, ast.Call) else d).endswith("atomic") for d in node.decorator_list)
                    out.append({"name": node.name, "start": node.lineno, "end": node.end_lineno or node.lineno, "tx": [], "atomic": atomic,
                                "method": id(node) in methods})
                elif isinstance(node, (ast.With, ast.AsyncWith)):
                    for item in node.items:
                        e = item.context_expr
                        name = _dotted(e.func) if isinstance(e, ast.Call) else ""
                        if name and PY_TX_WITH.search(name) and not re.search(r"(?:^|\.)(?:lock|open)", name):
                            blocks.append((node.lineno, node.end_lineno or node.lineno, f"with {name}()"))
            for b in blocks:            # a block belongs to the innermost function around it
                fn = min((f for f in out if f["start"] <= b[0] <= f["end"]), key=lambda f: f["end"] - f["start"], default=None)
                if fn is not None:
                    fn["tx"].append(b)
            self.fns[rel] = out
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    f = node.func
                    nm = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
                    if nm:
                        self.callers.setdefault(nm, []).append((rel, node.lineno))
                    for a in node.args:      # a function handed on as a value (`shared_task(...)(fn)`, `executor.submit(fn)`)
                        if isinstance(a, ast.Name):
                            self.callers.setdefault(a.id, []).append((rel, node.lineno))

    def _names(self, f: str, stem: str) -> bool:
        """File f names the module `stem` (an import of it, or `stem.fn(...)`)."""
        key = (f, stem)
        memo = self.__dict__.setdefault("_memo", {})
        if key not in memo:
            memo[key] = stem in self.text.get(f, "") and re.search(rf"\b{re.escape(stem)}\b", self.text[f]) is not None
        return memo[key]

    def enclosing(self, rel: str, line: int) -> dict | None:
        best = None
        for f in self.fns.get(rel) or []:
            if f["start"] <= line <= f["end"] and (best is None or f["start"] >= best["start"]):
                best = f
        return best

    def calls_to(self, rel: str, name: str) -> list[tuple[str, int]]:
        stem = rel.rsplit("/", 1)[-1][:-3]
        out = []
        for f, line in self.callers.get(name) or []:
            if f == rel or self._names(f, stem):
                fn = self.enclosing(f, line)
                if fn is None or fn["name"] != name or f != rel:
                    out.append((f, line))
        return out


def _dotted(node) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        inner = _dotted(node.value)
        return f"{inner}.{node.attr}" if inner else node.attr
    if isinstance(node, ast.Call):
        return _dotted(node.func)
    return ""


def _py_walk(root: Path, lp: dict, idx: PyIndex, cfg: dict, cache: dict) -> list[dict]:
    """Every call path up from the loop: [{path: [file:line fn], tx: {...} | None, tasks: [limit]}]."""
    rel, line = str(lp.get("file")), int(lp.get("line") or 0)
    out: list[dict] = []
    seen: set = set()

    def go(rel: str, line: int, path: list[str], tx: dict | None, depth: int):
        fn = idx.enclosing(rel, line)
        if fn is None or (rel, fn["start"]) in seen or len(out) > 50:
            return
        seen.add((rel, fn["start"]))
        here = path + [f"{rel}:{fn['start']}-{fn['end']} {fn['name']}"]
        if tx is None:
            blk = next((b for b in fn["tx"] if b[0] <= line <= b[1]), None)
            if blk:
                tx = {"file": rel, "line": blk[0], "words": blk[2], "depth": depth}
            elif fn["atomic"]:
                tx = {"file": rel, "line": fn["start"], "words": "an atomic decorator", "depth": depth}
        lim = L.task_limit(fn["name"], root, cache)
        callers = idx.calls_to(rel, fn["name"]) if depth < int(cfg["max_call_depth"]) else []
        if lim or not callers:
            out.append({"path": here, "tx": tx, "limits": [lim] if lim else []})
        for f, ln in callers:
            go(f, ln, here, tx, depth + 1)
    go(rel, line, [], None, 0)
    return out


# --- TypeScript / JavaScript ---------------------------------------------------------------------------------------------

TS_TX = re.compile(r"\.\s*(\$transaction|transaction)\s*\(")


class TsFiles:
    """The repository's TypeScript/JavaScript files: raw text read once, comments and strings stripped only for the
    files a walk opens (loopcommit._strip), callers found among the files whose text holds the name."""

    def __init__(self, root: Path, cache: dict):
        from ... import loopcommit as LC
        self.LC, self.root = LC, root
        self.raw = {f: L._read(root, f) for f in L._files(root, cache) if LC.lang_of(f) == "node"}
        self._code: dict[str, list[str]] = {}

    def get(self, rel: str):
        if rel not in self.raw:
            return None
        if rel not in self._code:
            self._code[rel] = self.LC._strip(self.raw[rel].splitlines(), "node")[1]
        return (None, self._code[rel])

    def callers(self, rel: str, name: str) -> list[tuple[str, int, int]]:
        stem = rel.rsplit("/", 1)[-1].split(".")[0]
        imports = re.compile(rf"from\s+['\"][^'\"]*\b{re.escape(stem)}(?:\.[cm]?[jt]s)?['\"]|import\(\s*['\"][^'\"]*\b{re.escape(stem)}\b")
        call = re.compile(rf"(?<![\w$])(?:\.\s*)?{re.escape(name)}\s*(?:<[^()]*>\s*)?\(")
        out = []
        for f, text in self.raw.items():
            if name not in text or self.LC.TEST_FILE["node"].search(f) or (f != rel and not imports.search(text)):
                continue
            for i, line in enumerate(self.get(f)[1]):
                if name in line and not self.LC._def_name("node", line):
                    out += [(f, i, m.start()) for m in call.finditer(line)]
        return out


def _ts_walk(root: Path, lp: dict, cfg: dict, files: "TsFiles") -> list[dict]:
    from ... import loopcommit as LC
    rel, line = str(lp.get("file")), int(lp.get("line") or 0)
    out: list[dict] = []
    seen: set = set()

    def tx_at(code: list[str], fn: tuple, at: int, col: int | None) -> dict | None:
        best = None
        for i in range(fn[0], at + 1):
            for m in TS_TX.finditer(code[i]):
                if i == at and col is not None and m.start() > col:
                    continue
                j, k = LC._paren_end(code, i, m.end() - 1)
                if (j, k) > (at, col if col is not None else 0) and (best is None or (i, m.start()) > (best[0], best[1])):
                    best = (i, m.start(), j, k, m.group(1))
        if best is None:
            return None
        i, c0, j, k, name = best
        args = "\n".join([code[i][c0:]] + code[i + 1:j] + ([code[j][:k + 1]] if j > i else []))
        if name == "$transaction" and re.match(r"\.\s*\$transaction\s*\(\s*\[", args):
            return None                 # the batch form takes a list of statements: no callback, no loop inside
        return {"line": i + 1, "words": f".{name}(...)", "args": args, "prisma": name == "$transaction"}

    def go(rel: str, at: int, col: int | None, path: list[str], tx: dict | None, depth: int):
        text_code = files.get(rel)
        if not text_code or len(out) > 50:
            return
        code = text_code[1]
        fn = LC._enclosing_fn("node", code, min(at, len(code) - 1))
        if fn is None or (rel, fn[0]) in seen:
            return
        seen.add((rel, fn[0]))
        here = path + [f"{rel}:{fn[0] + 1}-{fn[1] + 1} {fn[2] or '(module)'}"]
        lims = []
        if tx is None:
            got = tx_at(code, fn, at, col)
            if got:
                tx = {"file": rel, "line": got["line"], "words": got["words"], "depth": depth}
                if got["prisma"]:
                    lims.append(L.prisma_timeout(got["args"], f"{rel}:{got['line']}", cfg))
        callers = [] if not fn[2] or depth >= int(cfg["max_call_depth"]) else files.callers(rel, fn[2])
        if lims or not callers:
            out.append({"path": here, "tx": tx, "limits": lims})
        for f, i, c in callers[:20]:
            go(f, i, c, here, tx, depth + 1)
    go(rel, line - 1, None, [], None, 0)
    return out


def _code_of(root: Path, rel: str, a: int, b: int) -> str:
    """Lines a..b of a file without comments and string literals."""
    lines = L._read(root, rel).splitlines()[a - 1:b]
    if rel.endswith(".py"):
        import io
        import tokenize
        out = []
        try:
            for t in tokenize.generate_tokens(io.StringIO("\n".join(x.strip() for x in lines)).readline):
                if t.type not in (tokenize.COMMENT, tokenize.STRING):
                    out.append(t.string)
        except (tokenize.TokenError, IndentationError, SyntaxError):
            pass
        return " ".join(out)
    from ... import loopcommit as LC
    return "\n".join(LC._strip(lines, "node")[1])


def _spans(root: Path, held: list[dict], py: "PyIndex | None") -> list[tuple[str, int, int]]:
    """(file, first, last line) of each function on the unit's paths, and of the functions they call in their own file."""
    spans = []
    for p in held:
        for x in p["path"]:
            m = re.match(r"(.+):(\d+)-(\d+) (.*)$", x)
            if m:
                spans.append((m.group(1), int(m.group(2)), int(m.group(3))))
    # every path repeats the functions near the loop (50 paths up a deep call tree held the same few hundred times): each
    # function's code is read once, and the names it calls are found in one pass, not one search per function of its file
    # what a function calls is kept on the index, for every path and every loop after this one
    spans = list(dict.fromkeys(spans))
    more = []
    memo = py.__dict__.setdefault("_called", {}) if py is not None else {}
    for rel, a, b in spans:
        if py is not None and rel.endswith(".py"):
            if (rel, a, b) not in memo:
                code = _code_of(root, rel, a, b)
                bare = set(BARE_CALL.findall(code))
                by_self = set(SELF_CALL.findall(code))
                # a method by self./cls., a function by its bare name (never its def)
                memo[(rel, a, b)] = [(rel, f["start"], f["end"]) for f in py.fns.get(rel) or []
                                     if not (a <= f["start"] <= b) and f["name"] in (by_self if f.get("method") else bare)]
            more += memo[(rel, a, b)]
    return list(dict.fromkeys(spans + more))


BARE_CALL = re.compile(r"(?<!\bdef )(?<![\w.] )(?<![\w.])\b([^\W\d]\w*)\s*\(")
SELF_CALL = re.compile(r"\b(?:self|cls)\s*\.\s*([^\W\d]\w*)\s*\(")


def _reads_file(root: Path, spans: list[tuple[str, int, int]]) -> str:
    """file:line of a function on the unit's path (or one it calls in its own file) that reads an uploaded or parsed
    file, by its code only (comments and strings left out); "" when none does."""
    for rel, a, b in spans:
        if UPLOAD.search(_code_of(root, rel, a, b)):
            return f"{rel}:{a}"
    return ""


# --- caps -----------------------------------------------------------------------------------------------------------

def _guards(root: Path, spans: list[tuple[str, int, int]], cache: dict | None = None):
    """(bound text, file, line) of each input cap in the code of the path's functions: a cap passed by keyword
    (`parse_rows(f, max_rows=MAX_X)`), or a length check that refuses past a bound
    (`if len(rows) > MAX_X: raise`, `not 1 <= len(rows) <= MAX_X`, `if (items.length > 500) throw`). `cache` keeps
    each file's lines and each function's guards for the next path and the next loop."""
    cache = cache if cache is not None else {}
    lines_of, memo = cache.setdefault("lines", {}), cache.setdefault("guards", {})
    for rel, a, b in spans:
        if (rel, a, b) not in memo:
            if rel not in lines_of:
                lines_of[rel] = L._read(root, rel).splitlines()
            lines, got = lines_of[rel], []
            for i in range(a - 1, min(b, len(lines))):
                text = lines[i]
                for m in CAP_KW.finditer(text):
                    got.append((m.group(2), m.group(2) if m.group(2)[0].isalpha() else m.group(1), rel, i + 1))
                for m in LEN_GUARD.finditer(text):
                    bound = m.group(1) or m.group(2)
                    if REFUSE.search("\n".join(lines[i:i + 6])):
                        got.append((bound, bound if bound[0].isalpha() else "a length check", rel, i + 1))
            memo[(rel, a, b)] = got
        yield from memo[(rel, a, b)]


def _cap(root: Path, files: list[str], cache: dict, per_path: list[list[tuple[str, int, int]]] | None = None) -> dict | None:
    """The smallest row cap named in the path's files (or a file they import), or else the cap the code of every path
    checks (`_guards`; the largest of the paths' smallest: a path with none leaves the unit uncapped): {rows, name, file, line}."""
    names: set[str] = set()
    texts = {f: L._read(root, f) for f in files}
    for f, t in list(texts.items()):
        for m in re.finditer(r"""from\s+['"](@/|\.{1,2}/)([^'"]+)['"]""", t):
            base = "" if m.group(1) == "@/" else str(Path(f).parent / m.group(1))
            for ext in (".ts", ".tsx", ".js", "/index.ts"):
                cand = str(Path(base) / (m.group(2) + ext)).lstrip("./") if base else m.group(2) + ext
                cand = re.sub(r"^(\./)+", "", cand)
                if cand not in texts and (root / cand).is_file():
                    texts[cand] = L._read(root, cand)
                    break
    cap_names = cache.setdefault("cap_names", {})
    for f, t in texts.items():
        if f not in cap_names:
            cap_names[f] = set(CAP_NAME.findall(t))
        names |= cap_names[f]
    best = None
    for name in sorted(names):
        v, where = _const_value(root, name, texts, cache)
        if v and v >= 2 and (best is None or v < best["rows"]):
            best = {"rows": int(v), "name": name, "file": where[0], "line": where[1]}
    loosest = None
    for spans in per_path or []:
        least = None
        for bound, name, rel, line in _guards(root, spans, cache):
            v = _const_value(root, bound, {rel: L._read(root, rel)}, cache)[0] if bound[0].isalpha() else L.number(bound)
            if v and v >= 2 and (least is None or v < least["rows"]):
                least = {"rows": int(v), "name": name, "file": rel, "line": line}
        if least is None:
            loosest = None
            break
        if loosest is None or least["rows"] > loosest["rows"]:
            loosest = least
    if loosest and (best is None or loosest["rows"] < best["rows"]):
        best = loosest
    return best


def _const_value(root: Path, name: str, texts: dict, cache: dict, depth: int = 0):
    rx = re.compile(rf"\b{re.escape(name)}\s*(?::\s*\w+\s*)?=\s*([^;\n]+)")
    pool = list(texts.items())
    if depth or not any(rx.search(t) for t in texts.values()):
        pool += [(f, None) for f in L._files(root, cache) if re.search(r"\.(py|[cm]?[jt]sx?)$", f)]
    for f, t in pool:
        t = t if t is not None else L._read(root, f)
        if name not in t:
            continue
        m = rx.search(t)
        if not m:
            continue
        expr = m.group(1).strip().rstrip(",")
        v = L.number(expr)
        if v is None and depth < 2 and re.fullmatch(r"[A-Z][A-Z0-9_]*", expr):
            return _const_value(root, expr, {}, cache, depth + 1)
        if v is not None:
            return v, (f, t[:m.start()].count("\n") + 1)
    return None, ("", 0)


# A row cap written on the read itself, in the forms the ORMs and drivers take: `.limit(N)` / `.Limit(N)` (SQLAlchemy,
# Django querysets, ActiveRecord, Drizzle, Knex, TypeORM's query builder, GORM, MongoDB cursors), `limit: N` / `take: N`
# / `first: N` (Prisma, Sequelize, TypeORM, Ecto keyword queries), `.take(N)`, `.first(N)` (ActiveRecord), a page size
# (`per_page`, `page_size`, `perPage`, `pageSize`), SQL's `LIMIT N` / `FETCH FIRST N`, and a slice `[:N]` / `.slice(0, N)`.
_N = r"([A-Za-z_][\w.]*|\d[\d_]*)"
READ_CAP = re.compile(r"(?:\.|\|>\s*)(?:limit|Limit|take|first)\(\s*\^?" + _N + r"\s*\)"
                      r"|\b(?:limit|take|first|per_page|page_size|perPage|pageSize)\s*[:=]\s*\^?" + _N
                      + r"|\bLIMIT\s+" + _N + r"|\bFETCH\s+FIRST\s+" + _N
                      + r"|\[\s*(?:0\s*)?:\s*" + _N + r"\s*\]|\.slice\(\s*0\s*,\s*" + _N + r"\s*\)")


def _expression_at(text: str, start: int, limit: int = 1500) -> str:
    """The expression that starts at `start`: to the end of its line once brackets close, a line that starts with a
    `.` (a chained call) or a pipe continuing it."""
    depth, i, end = 0, start, min(len(text), start + limit)
    while i < end:
        ch = text[i]
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch in ";\n" and depth <= 0:
            rest = text[i + 1:end].lstrip()
            if ch == ";" or not rest.startswith((".", "|>", "?.")):
                break
        i += 1
    return text[start:i]


def read_cap(root: Path, loop: dict, cache: dict | None = None) -> dict | None:
    """The row cap on the read the loop iterates ({rows, name, file, line}), read in the loop's own file: the loop's
    collection (`over`) written with a cap, or the name it iterates assigned from a capped read in the lines above it.
    A cap that is a number, or a constant whose value is one; a cap the caller passes in is not read here."""
    rel, line, over = str(loop.get("file") or ""), int(loop.get("line") or 0), str(loop.get("over") or "").strip()
    if not rel or not line or not over:
        return None
    root, cache = Path(root), cache if cache is not None else {}
    text = L._read(root, rel)
    if not text:
        return None
    lines = text.splitlines(keepends=True)
    loop_at = sum(len(x) for x in lines[:line - 1])
    exprs = [over]
    head = text[max(0, loop_at - 6000):loop_at]
    if re.fullmatch(r"[A-Za-z_][\w]*", over):
        found = list(re.finditer(rf"(?:^|[^\w.]){re.escape(over)}\s*(?::[^=\n]+)?(?::=|=(?!=))\s*", head))
        if found:
            exprs.append(_expression_at(head, found[-1].end()))
    for expr in exprs:
        for m in READ_CAP.finditer(expr):
            bound = next(g for g in m.groups() if g)
            if bound[0].isdigit():
                v = L.number(bound)
            elif re.fullmatch(r"[A-Z][A-Z0-9_]*", bound.rsplit(".", 1)[-1]):     # a constant: its value, wherever defined
                v = _const_value(root, bound.rsplit(".", 1)[-1], {rel: text}, cache)[0]
            else:       # a local name: only a number assigned to it just above
                local = list(re.finditer(rf"(?:^|[^\w.]){re.escape(bound)}\s*(?::[^=\n]+)?(?::=|=(?!=))\s*(\d[\d_]*)\s*$", head, re.M))
                v = L.number(local[-1].group(1)) if local else None
            if v and v >= 1:
                return {"rows": int(v), "name": bound, "file": rel, "line": line}
    return None


def input_cap(root: Path, loop: dict, state: dict | None = None) -> dict | None:
    """The cap every call path of a Python loop ({file, line, function}) puts on what it loops over (`_cap` over the
    path's functions), or None. `state` keeps the index between calls. A loop over a capped read (`read_cap`, any
    language) is capped."""
    rel = str(loop.get("file") or "")
    root, state = Path(root), state if state is not None else {}
    state.setdefault("cache", {})
    got = read_cap(root, loop, state["cache"])
    if got or not rel.endswith(".py"):
        return got
    py = state.get("py") or PyIndex(root, state["cache"])
    state["py"] = py
    paths = _py_walk(root, loop, py, {**DEFAULTS, **L.DEFAULTS}, state["cache"])
    if not paths:
        return None
    files = sorted({x.split(":", 1)[0] for p in paths for x in p["path"]})
    return _cap(root, files, state["cache"], [_spans(root, [p], py) for p in paths])


# --- the rule -------------------------------------------------------------------------------------------------------

def units(root: Path, inventory: dict, cfg: dict | None = None) -> list[dict]:
    """The candidates: one per loop that is a unit (see the module text); `limit` None when no limit is stated."""
    from .. import site_id
    cfg = {**DEFAULTS, **L.DEFAULTS, **(cfg or {})}
    root = Path(root)
    cache: dict = {}
    py: PyIndex | None = None
    ts: TsFiles | None = None
    out = []
    atomic_requests = None
    for u in loops(inventory):
        lp = u["loop"]
        rel = str(lp.get("file") or "")
        if lp.get("source") == "query":       # the cheap test first: a read with a LIMIT or scoped to one owner is no unit
            drv = _driver_sql(inventory, lp)
            if not drv or any(re.search(r"\bLIMIT\b|\bFETCH\s+FIRST\b", s, re.I) or scoped(s) for s in drv):
                continue
        if rel.endswith(".py"):
            py = py or PyIndex(root, cache)
            paths = _py_walk(root, lp, py, cfg, cache)
        elif re.search(r"\.[cm]?[jt]sx?$", rel):
            ts = ts or TsFiles(root, cache)
            paths = _ts_walk(root, lp, cfg, ts)
        else:
            continue
        http = sorted({o.get("file") for m in u["members"] for o in m["origins"] if o.get("kind") == "http" and o.get("file")})
        if rel.endswith(".py") and http and not any(p["tx"] for p in paths):
            if atomic_requests is None:
                atomic_requests = next(({"file": f, "line": py.text[f][:m.start()].count("\n") + 1, "words": "ATOMIC_REQUESTS",
                                         "depth": 99} for f in py.text for m in [re.search(r"^\s*['\"]?ATOMIC_REQUESTS['\"]?\s*[:=]\s*True", py.text[f], re.M)] if m), {})
            if atomic_requests:
                for p in paths:
                    p["tx"] = dict(atomic_requests)
        held = [p for p in paths if p["tx"]]
        if not held:
            continue
        # the set grows: a query with no LIMIT, or a file the path reads
        path_files = sorted({x.split(":", 1)[0] for p in held for x in p["path"]})
        pyx = py if rel.endswith(".py") else None
        spans = _spans(root, held, pyx)
        if lp.get("source") == "query":
            growth = "a query with no LIMIT"
        else:
            hit = _reads_file(root, spans)
            if not hit:
                continue
            growth = f"rows of a file the code reads ({hit})"
        lims = [x for p in held for x in p["limits"]]
        if http:
            if rel.endswith(".py"):
                r = L.request(root, cache, cfg)
                lims += [r] if r else []
            else:
                lims += [x for f in http for x in [L.route(root, f, cache)] if x]
        t = L.transaction_timeout(root, cache)
        lims += [t] if t else []
        lims = sorted({(x["kind"], x["file"], x["line"]): x for x in lims}.values(), key=lambda x: x["seconds"])
        tx = min((p["tx"] for p in held), key=lambda t: t.get("depth", 0))
        writes = [m for m in u["members"] if m["write"]]
        out.append({"id": site_id("scale", rel, str(lp.get("function") or ""), f"longrun:{rel}:{lp.get('line')}"),
                    "rule": "longrun", "file": rel, "line": int(lp.get("line") or 0), "symbol": lp.get("function") or "",
                    "loop": lp, "growth": growth, "transaction": tx, "limits": lims, "limit": lims[0] if lims else None,
                    "cap": _cap(root, path_files, cache, [_spans(root, [p], pyx) for p in held]), "paths": [p["path"] for p in held][:5], "http": http,
                    "members": [{k: v for k, v in m.items() if k != "origins"} for m in u["members"]],
                    "writes": len(writes), "tables_written": sorted({t for m in writes for t in m["tables"]})})
        if len(out) >= int(cfg["max_units"]):
            break
    # the unit is the transaction: of several loops one transaction holds, the one with the most writes stands for it
    best: dict[tuple, dict] = {}
    for c in out:
        k = (c["transaction"]["file"], c["transaction"]["line"])
        if k not in best or (c["writes"], len(c["members"])) > (best[k]["writes"], len(best[k]["members"])):
            best[k] = c
    return [c for c in out if best[(c["transaction"]["file"], c["transaction"]["line"])] is c]
