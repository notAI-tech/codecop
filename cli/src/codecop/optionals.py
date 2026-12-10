"""Optional filters an ORM translation left as «optional: ...»: written as SQL, and which of them the measured statement keeps.

A filter the code adds under a condition (`if q: stmt = stmt.where(...)`, a ternary `where`) is one of the forms the
statement runs in. The form measured is the one that costs the most to run: a substring match (`LIKE '%' || q || '%'`,
`ILIKE`, a regular expression) reads every row the rest of the statement leaves, so when one is there it is measured,
and the optional filters that only narrow (an equality, a range) are left out. Without one, every optional filter is
measured in (the form with all of them written). An optional filter that is not written as SQL (an ORM call CodeCop does
not translate) is left out: the statement without it is one of its real forms. What was kept and left out is said on
the site (`optional_filters`), never dropped silently.
"""

from __future__ import annotations

import re

# where a value of the code stands: the right side of a comparison, a pattern, a concatenation or an array operator
_OPERATOR = re.compile(r"(?:<>|!=|>=|<=|=|>|<|\|\||&&|<@|@>|\bNOT\s+I?LIKE\b|\bI?LIKE\b)\s*", re.I)
_WRAP = re.compile(r"(?:LOWER|UPPER|TRIM)\s*\(\s*", re.I)
_IDENT = re.compile(r"[A-Za-z_][\w.]*")
_SQL_WORDS = {"NULL", "TRUE", "FALSE", "CURRENT_TIMESTAMP", "CURRENT_DATE", "CURRENT_TIME", "LOCALTIMESTAMP", "ANY", "ALL",
              "NOW", "LOWER", "UPPER", "COALESCE", "CAST", "TRIM", "CONCAT", "SELECT", "EXISTS", "ARRAY"}
_STRING_PREFIX = {"f", "r", "b", "rb", "br", "fr", "rf", "u"}
SUBSTRING_MATCH = re.compile(r"\bI?LIKE\b|\bSIMILAR\s+TO\b|~\*?|\bREGEXP\b|\bMATCH\b", re.I)
_NARROWS = re.compile(r"<>|!=|>=|<=|=|>|<|&&|<@|@>|\bIN\b|\bIS\b|\bBETWEEN\b", re.I)
_NOT_SQL = re.compile(r"[A-Za-z_]\w*\.[A-Za-z_]\w*\.\w+\s*\(|\[|\b[frbu]'|\.c\.|\bself\.|\bawait\b|=>|\?\?|!==|===|"
                      r"\b(?:eq|ne|gte?|lte?|inArray|notInArray|isNull|isNotNull|ilike)\(|\bundefined\b")
_ARRAY_OP = re.compile(r"&&|<@|@>")
LEFT_OUT = "__codecop_left_out__"


def _group_end(text: str, i: int) -> int:
    """The index after the bracket group starting at text[i] ('(' or '['), quotes respected; -1 when it does not close."""
    pairs = {"(": ")", "[": "]"}
    stack, q = [], ""
    j = i
    while j < len(text):
        c = text[j]
        if q:
            if c == q:
                q = ""
        elif c in "'\"":
            q = c
        elif c in pairs:
            stack.append(pairs[c])
        elif stack and c == stack[-1]:
            stack.pop()
            if not stack:
                return j + 1
        j += 1
    return -1


def _string_end(text: str, i: int) -> int:
    q = text[i]
    j = text.find(q, i + 1)
    return j + 1 if j > 0 else -1


def code_values(text: str, tables: list[str], value) -> str:
    """`text` with each value of the code (a name, `f(x)`, `d['k']`, `obj.attr`, an f-string) on the value side of an
    operator written as a parameter from `value()`. A column of one of `tables` (`t.col`) and SQL's own words stay."""
    names = {t.lower() for t in tables}
    out, last, pos = [], 0, 0
    while True:
        m = _OPERATOR.search(text, pos)
        if not m:
            break
        i = m.end()
        w = _WRAP.match(text, i)
        if w:
            i = w.end()
        idm = _IDENT.match(text, i)
        pos = m.end()
        if not idm or (i > 0 and (text[i - 1].isalnum() or text[i - 1] in "_$")):
            continue
        ident, end = idm.group(0), idm.end()
        trailer = False
        while end < len(text):
            if text[end] in "([":
                e = _group_end(text, end)
                if e < 0:
                    break
                end, trailer = e, True
            elif text[end] in "'\"" and ident.lower() in _STRING_PREFIX and not trailer:
                e = _string_end(text, end)
                if e < 0:
                    break
                end, trailer = e, True
            else:
                break
        head = ident.split(".")[0].lower()
        if ident.upper() in _SQL_WORDS and (not trailer or text[idm.end():idm.end() + 1] == "("):
            continue
        if not trailer and "." in ident and head in names:
            continue
        if not trailer and re.fullmatch(r"\$\d+", ident):
            continue
        out.append(text[last:i] + value())
        last = pos = end
    out.append(text[last:])
    return "".join(out)


def is_sql(text: str) -> bool:
    """No ORM call, subscript, f-string or other source text of the code is left in it."""
    return not _NOT_SQL.search(text)


def choose(items: list[tuple[str, str | None]]) -> tuple[set[int], list[dict]]:
    """Which optional filters the measured statement keeps: (indexes kept, [{filter, why}] left out).
    `items`: (source text, SQL or None when it could not be written as SQL)."""
    expensive = [i for i, (_s, got) in enumerate(items) if got and SUBSTRING_MATCH.search(got)]
    kept, left = set(), []
    for i, (source, got) in enumerate(items):
        if got is None:
            left.append({"filter": source, "why": "not_written_as_sql"})
        elif _ARRAY_OP.search(got):
            # the baseline pass types a parameter by the column it is compared with, never an array operand
            left.append({"filter": got, "why": "array_operand_not_typed"})
        elif expensive and i not in expensive and _NARROWS.search(got):
            left.append({"filter": got, "why": "narrows_the_substring_match_measured"})
        else:
            kept.add(i)
    return kept, left


def drop_left_out(sql: str) -> str:
    """The statement with each left-out optional part (LEFT_OUT) taken out with its AND, and a WHERE / HAVING / ORDER BY
    left with nothing taken out too."""
    t = LEFT_OUT
    for _ in range(sql.count(t)):
        sql = re.sub(rf"\s+AND\s+{t}", "", sql, count=1, flags=re.I) if re.search(rf"\s+AND\s+{t}", sql, re.I) else \
            re.sub(rf"{t}\s+AND\s+", "", sql, count=1, flags=re.I)
    sql = re.sub(rf"\s*\b(?:WHERE|HAVING|ORDER\s+BY)\s+{t}(?=\s|\)|$)", "", sql, flags=re.I)
    return sql.replace(t, "TRUE")


# ---------------------------------------------------------------------------- an "all" value that switches a filter off
#
# Raw SQL takes a parameter twice, once as a guard: `(@site = 0 OR site_id = @site)`, `($1 IS NULL OR col = $1)`,
# `(:q = '' OR ...)`. With the "all" value the filter is gone. The bench binds a value from the table, so it measures the
# form with the filter. When a caller of the function that runs the statement passes the "all" value as a literal (one
# call up), or omits a parameter whose default is that value, the statement is measured with it bound, and the site says
# which caller (`optional_filters.all_value`). Otherwise it is measured as before, with one line that the other form
# exists. One statement, one finding: never one per form.

_PH = r"\$\d+|\?\d*|(?<![:\w]):[A-Za-z_]\w*|(?<![\w@])@[A-Za-z_]\w*|%\(\w+\)s|%s"
_NEUTRAL = r"0|''|NULL"
_CAST = r"(?:::\w+(?:\[\])?)?"        # PostgreSQL's `$2::text`
GUARD = re.compile(
    rf"\(\s*(?:(?P<p>{_PH}){_CAST}\s*(?:=|==)\s*(?P<v>{_NEUTRAL})|(?P<v2>{_NEUTRAL})\s*(?:=|==)\s*(?P<p3>{_PH}){_CAST}|"
    rf"(?P<pn>{_PH}){_CAST}\s+IS\s+(?P<vn>NULL))"
    rf"\s+OR\s+(?P<col>[\w.\"`]+)\s*(?:=|==|<=|>=|<|>|\bI?LIKE\b|\bIN\b)\s*(?:\(\s*(?P<p2i>{_PH}){_CAST}\s*\)|(?P<p2>{_PH}){_CAST})\s*\)", re.I)
_LITERAL = {"''": ('""', "''", "``"), "NULL": ("nil", "None", "null", "undefined")}


def guards(sql: str) -> list[dict]:
    """Every `(<p> = 0 OR <col> = <p>)`-like guard: {text, token, column, neutral, start, end}. The two placeholders must be
    the same name or number; two plain `?` (`%s`) count as one value the code passes twice."""
    out = []
    for m in GUARD.finditer(sql or ""):
        p = m.group("p") or m.group("p3") or m.group("pn")
        if p != (m.group("p2") or m.group("p2i")):
            continue
        neutral = (m.group("v") or m.group("v2") or m.group("vn")).upper()
        out.append({"text": m.group(0), "token": p, "column": m.group("col").strip('"`'), "neutral": neutral,
                    "start": m.start(), "end": m.end()})
    return out


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def _is_neutral(arg: str, neutral: str) -> bool:
    a = (arg or "").strip()
    if neutral == "NULL":
        return a in _LITERAL["NULL"]
    if neutral == "0":
        return bool(re.fullmatch(r"(?:\w+\()?0(?:\))?", a))       # 0, uint(0)
    return a in _LITERAL["''"]


_PLAIN_Q = r"(?<![\w?])\?(?![?|&\w-])"


def _bound_sql(sql: str, g: dict, value: str) -> str:
    """The statement with the guard's parameter bound to the literal: a named or numbered one everywhere (one value per
    name; the numbers after it renumbered), a plain `?` / `%s` in the guard only."""
    tok = g["token"]
    if tok in ("?", "%s"):
        bound = re.sub(re.escape(tok) if tok == "%s" else _PLAIN_Q, value, g["text"])
        return sql[:g["start"]] + bound + sql[g["end"]:]
    num = re.fullmatch(r"([$?])(\d+)", tok)
    if num:
        mark, n = num.group(1), int(num.group(2))
        pat = re.compile(rf"(?<![\w$?]){re.escape(mark)}(\d+)(?!\d)")
        return pat.sub(lambda m: value if int(m.group(1)) == n else
                       (f"{mark}{int(m.group(1)) - 1}" if int(m.group(1)) > n else m.group(0)), sql)
    return re.sub(rf"(?<![\w:@]){re.escape(tok)}(?!\w)", value, sql)


class _Repo:
    """Source lines of the repository, read once per file."""

    def __init__(self, root: str | None):
        from pathlib import Path
        self.root = Path(root) if root else None
        self._lines: dict[str, list[str]] = {}
        self._by_ext: dict[str, list[str]] = {}

    def lines(self, rel: str) -> list[str]:
        if rel not in self._lines:
            try:
                self._lines[rel] = (self.root / rel).read_text(errors="replace").splitlines() if self.root else []
            except OSError:
                self._lines[rel] = []
        return self._lines[rel]

    def files(self, ext: str) -> list[str]:
        if ext not in self._by_ext:
            skip = re.compile(r"(?:^|/)(?:node_modules|vendor|\.git|dist|build|\.venv|venv|__pycache__)(?:/|$)")
            self._by_ext[ext] = sorted(str(p.relative_to(self.root)) for p in self.root.rglob(f"*{ext}")
                                       if p.is_file() and not skip.search(str(p.relative_to(self.root)))) if self.root else []
        return self._by_ext[ext]


_REPOS: dict[str, _Repo] = {}


def _params(ls: list[str], at: int) -> list[str]:
    """Parameter names of the definition at line `at`; a Go method's receiver is not one."""
    from .shapes.together import _params_of
    if 0 <= at < len(ls) and re.match(r"\s*func\s*\(", ls[at]):
        ls = ls[:at] + [re.sub(r"^\s*func\s*\([^)]*\)", "func", ls[at])] + ls[at + 1:]
    return _params_of(ls, at) if at >= 0 else []


def _source_of(site: dict, g: dict, repo: _Repo, slot: int) -> tuple[str, list[str], int]:
    """(the code's expression bound to the guard's parameter, the enclosing function's parameters, its index there or -1)."""
    from .shapes.together import _call_args, _fn_at
    ls = repo.lines(site.get("file") or "")
    line = int(site.get("line") or 0)
    end = int(site.get("end_line") or line)
    if not ls or line < 1:
        return "", [], -1
    _fn, at = _fn_at(ls, line - 1)
    params = _params(ls, at)
    body = "\n".join(ls[max(at, 0):min(len(ls), end + 8)])
    tok = g["token"]
    key = re.sub(r"^[:@$]|^%\(|\)s$", "", tok)
    if re.fullmatch(r"[A-Za-z_]\w*", key):
        # a map or dict entry, a keyword argument or a named argument of the call; else the parameter of the same name
        kw = rf"|(?<![\w.]){re.escape(key)}\s*=\s*(?!=)([^,)\n]+)" if (site.get("file") or "").endswith(".py") else ""
        m = re.search(rf"[\"']{re.escape(key)}[\"']\s*:\s*([^,}}\n]+)|\bNamed\(\s*\"{re.escape(key)}\"\s*,\s*([^)\n]+)\)" + kw, body)
        expr = next(x for x in m.groups() if x) if m else next((p for p in params if _norm(p) == _norm(key)), "")
    else:
        sink = (site.get("sink") or "").split(".")[-1]
        text = "\n".join(ls[line - 1:min(len(ls), end + 8)])
        m = re.search(rf"\b{re.escape(sink)}\s*\(", text) if sink else None
        args = _call_args(text, m.end() - 1)[1:] if m else []
        if len(args) == 1 and args[0][:1] in "([":
            args = _call_args(args[0], 0) if args[0][:1] == "(" else [a.strip() for a in args[0].strip("[]").split(",")]
        n = int(tok[1:]) - 1 if re.fullmatch(r"[$?]\d+", tok) else slot
        expr = args[n] if 0 <= n < len(args) else ""
    expr = expr.strip()
    idx = params.index(expr) if expr in params else -1
    if idx < 0 and re.fullmatch(r"\w+", expr):
        idx = next((i for i, p in enumerate(params) if _norm(p) == _norm(expr)), -1)
    return expr, params, idx


def _callers(site: dict, repo: _Repo, idx: int, param: str, neutral: str, cap: int) -> list[str]:
    """`file:line` of each call (one up) of the site's function that passes the neutral literal at `idx` or by name, or
    omits a parameter whose default is it."""
    from .discover.base import is_test_path
    from .shapes.together import _call_args, _fn_at
    ls = repo.lines(site.get("file") or "")
    fn, at = _fn_at(ls, int(site.get("line") or 1) - 1)
    if not fn or at < 0:
        return []
    sig = " ".join(ls[at:at + 12])
    default = re.search(rf"\b{re.escape(param)}\s*(?::[^=,)]*)?=\s*([^,)]+)", sig) if param else None
    omitted_ok = bool(default and _is_neutral(default.group(1), neutral))
    ext = "." + (site.get("file") or "").rsplit(".", 1)[-1]
    # a method is called on an object (`x.fn(`); a plain function bare or through its module (`fn(`, `mod.fn(`)
    method = "." in (site.get("symbol") or "")
    call = re.compile(rf"\.{re.escape(fn)}\s*\(" if method else rf"(?<![\w])(?:(\w+)\.)?{re.escape(fn)}\s*\(")
    here = site.get("file") or ""
    module = here.rsplit("/", 2)[-2] if ext == ".go" and "/" in here else here.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    define = re.compile(rf"\b(?:func|def|function)\s+(?:\([^)]*\)\s*)?{re.escape(fn)}\b")
    kwarg = re.compile(r"^(\w+)\s*=(?!=)\s*(.*)$", re.S)
    out = []
    for rel in repo.files(ext):
        if is_test_path(rel):
            continue            # a test's call is not a form production sends
        text = "\n".join(repo.lines(rel))
        if fn not in text:
            continue
        flines = repo.lines(rel)
        same = rel == here or (ext == ".go" and rel.rsplit("/", 1)[0] == here.rsplit("/", 1)[0])
        names = {module} | set(re.findall(rf"\b{re.escape(module)}\s+as\s+(\w+)", text)) \
            | set(re.findall(rf"^\s*(\w+)\s+\"[^\"]*/{re.escape(module)}\"", text, re.M))
        for m in call.finditer(text):
            if not method and not (same and not m.group(1) or m.group(1) in names
                                   or not m.group(1) and re.search(rf"\bimport\b[^\n]*\b{re.escape(fn)}\b", text)):
                continue            # another module's function of the same name
            ln = text.count("\n", 0, m.start())
            if define.search(flines[ln]) or re.match(r"\s*(?:#|//|\*)", flines[ln]) \
                    or (text.count('"""', 0, m.start()) + text.count("'''", 0, m.start())) % 2:
                continue            # its definition, a comment, a docstring's words
            args = _call_args(text, m.end() - 1)
            pos = [a for a in args if not kwarg.match(a)]
            kw = {k: v for k, v in (kwarg.match(a).groups() for a in args if kwarg.match(a))}
            if (0 <= idx < len(pos) and _is_neutral(pos[idx], neutral)) or (param in kw and _is_neutral(kw[param], neutral)) \
                    or (omitted_ok and idx >= len(pos) and param not in kw):
                out.append(f"{rel}:{ln + 1}")
                if len(out) >= cap:
                    return out
    return out


def all_value_form(site: dict, inventory: dict | None, max_callers: int = 20) -> tuple[dict, list[str]]:
    """(the site, in the form a caller really sends, and lines for the finding). A copy when it has a guard."""
    sql = site.get("sql") or ""
    found = guards(sql)
    if not found:
        return site, []
    root = ((inventory or {}).get("repo") or {}).get("root")
    repo = _REPOS.setdefault(root or "", _Repo(root))
    notes, records, bind = [], [], []
    for g in found:
        slot = len(re.findall(rf"{_PLAIN_Q}|%s", sql[:g["start"]])) if g["token"] in ("?", "%s") else -1
        expr, params, idx = _source_of(site, g, repo, slot)
        value = g["neutral"]
        if expr and _is_neutral(expr, value):
            callers = [f"{site.get('file')}:{site.get('line')}"]
        else:
            callers = _callers(site, repo, idx, params[idx], value, max_callers) if idx >= 0 else []
        guard = re.sub(r"\s+", " ", g["text"])
        records.append({"guard": guard, "column": g["column"], "value": value, "callers": callers, "bound": bool(callers)})
        if callers:
            bind.append(g)
            notes.append(f"measured with {g['token']} = {value}, the value that switches off the filter on {g['column']} "
                         f"({guard}): passed by {callers[0]}" + (f" and {len(callers) - 1} more caller(s)" if len(callers) > 1 else ""))
        else:
            notes.append(f"the statement also runs with the filter on {g['column']} switched off ({guard} with {g['token']} = "
                         f"{value}); no caller was found passing that value, so the filtered form is measured")
    new_sql = sql
    # plain `?` in place, last first (positions hold); then names, and numbers from the highest (renumbering holds)
    for g in sorted([g for g in bind if g["token"] in ("?", "%s")], key=lambda g: -g["start"]):
        new_sql = _bound_sql(new_sql, g, g["neutral"])
    done_tokens: set[str] = set()
    for g in sorted([g for g in bind if g["token"] not in ("?", "%s")],
                    key=lambda g: -int(g["token"][1:]) if re.fullmatch(r"[$?]\d+", g["token"]) else 0):
        if g["token"] not in done_tokens:
            new_sql = _bound_sql(new_sql, g, g["neutral"])
            done_tokens.add(g["token"])
    done = {**site, "sql": new_sql}
    done["optional_filters"] = {**(site.get("optional_filters") or {}), "all_value": records}
    return done, notes
