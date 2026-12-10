"""What the code does with a read's result: `result_use`.

A count, or a list of rows, that the code only tests for being there (`count > 0`, `len(rows) == 0`,
`rows.length === 0`, `if not rows`, `row == nil`) answers a yes/no question: EXISTS, or LIMIT 1, gives the same
answer and stops at the first row. The test is often not next to the statement: a repository method returns the
count and its caller compares it with zero, one or two calls up. This module follows the result from the statement,
through the function that runs it, up the call graph `origins` builds, as far as the result is handed on unchanged.

Per read site (statement `select`), `result_use`:

  site      what the site's own function does with the result: `exists` / `at_least` (compared with a small number),
            `value` (used otherwise), `returned` (handed to the caller), `unused`
  callers   one entry per call of a function that hands the result on, with the same words, the file, line and
            function of the use, `hop` (calls up from the site's function) and the `test` text
  exists_only / uses_value   counts of those entries

What is read is text: the function's lines, the names the result is assigned to, the names assigned from those, and
every later mention of them. A mention that is not an assignment from it, a test against a small number, a return or
an out-parameter of a row scan makes the use `value`: when in doubt the result is said to be used.

Rows the code only reduces to numbers (reductions.py has the forms): `distinct` (`new Set(rows.map(r => r.x)).size`,
`len({r.x for r in rows})`, a Prisma `distinct: [...]` read only counted), `tally` (a loop, `forEach` or `reduce` whose
every statement adds 1 or a column to a counter or to a map keyed by columns, `Counter(r.k for r in rows)`,
`sum(r.v for r in rows)`), with `keys` / `tallies` saying what. A name of `const [a, { data: b }] = await
Promise.all([...])` is followed from the element that holds the statement.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, fields, replace

from . import reductions as R


@dataclass
class Settings:
    """`[discover.origins]` keys: result_use 0 turns the pass off."""

    result_use: int = 1
    result_use_hops: int = 2        # calls up from the site's function the result is followed through (thin wrappers)
    result_use_callers: int = 20    # callers of one function read
    result_use_max_n: int = 10      # `count > n` with n at most this is a yes/no question (LIMIT n + 1)
    result_use_fn_lines: int = 600  # longest function read

    @classmethod
    def of(cls, value) -> "Settings":
        if isinstance(value, cls):
            return value
        if not isinstance(value, dict):
            value = {f.name: getattr(value, f.name) for f in fields(cls) if hasattr(value, f.name)} if value is not None else {}
        known = {f.name for f in fields(cls)}
        return replace(cls(), **{k: int(v) for k, v in value.items() if k in known and v is not None})


ERROR_NAMES = {"err", "error", "e", "_", "ok", "exc", "ex", "errs", "cancel", "ctx"}
ERROR_NAME = re.compile(r"[a-z][a-z0-9]*Err\d*|[a-z]{1,4}err\d*")    # `cerr`, `hErr`, `fetchErr`


def _err(name: str) -> bool:
    return name in ERROR_NAMES or bool(ERROR_NAME.fullmatch(name))


CMP = r"(==|===|!=|!==|>=|<=|>|<)"
LIT = r"(\d+|nil|None|null|undefined)"
# what may follow a name and still stand for its value: `.length`, `.scalar_one()`, `[0]`, `?.count`, `!`
ACC = r"(?:\s*(?:\?\.|\.)\s*[\w$]+(?:\s*\(\s*\))?|\s*\??\.?\[\s*(?:0|\"\w+\"|'\w+')\s*\]|!(?!=))*"
# for a statement that returns rows (not a count) only what says how many rows there are, or fetches them: `rows.length`,
# `result.scalars().all()`; `row.billed` is a column's value, a use of the rows
ACC_ROWS = (r"(?:\s*(?:\?\.|\.)\s*(?:length|size|count|rowcount|rows|all|first|one|one_or_none|scalar|scalars|scalar_one|"
            r"scalar_one_or_none|fetchone|fetchall|fetchrow|fetch|Rows|Len|json)\b(?:\s*\(\s*\))?|!(?!=))*")
PRISMA_DISTINCT = re.compile(r"\bdistinct\s*:\s*(\[[^\]]*\]|[\"'][\w$]+[\"'])")
RETURNING = re.compile(r"\bRETURNING\b", re.I)
COUNT_STATEMENT = re.compile(r"^\s*SELECT\s+(?:CAST\s*\(\s*)?count\s*\(", re.I)
WRAP_OPEN = r"(?:(?:len|Number|int|parseInt|BigInt|bool|Boolean|count)\s*\(\s*)?"
STRIP_TAIL = r"(?:\s*\))?(?:\s*(?:\?\?|\bor\b|\|\|)\s*0)?"
GO_ASSIGN = re.compile(r"^\s*(?:var\s+)?([A-Za-z_][\w]*(?:\s*,\s*[A-Za-z_][\w]*)*)\s*(?::=|=(?!=))")
TS_ASSIGN = re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+(\[[^\]]*\]|\{[^}]*\}|[\w$]+)\s*(?::[^=]+)?=(?![=>])")
TS_REASSIGN = re.compile(r"^\s*([\w$]+)\s*=(?![=>])")
PY_ASSIGN = re.compile(r"^\s*([A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)\s*(?::\s*[^=]+)?=(?!=)")
# a line that ends like this goes on on the next line (a `{` ends a line that opens a block, unless it opens an object)
CONTINUES_AFTER = re.compile(r"(?:[(\[,.=+\-*/?:&|\\]|=>|[=(,:]\s*\{|\band|\bor|\bnot)\s*$")
STRINGS = re.compile(r"\"(?:[^\"\\\n]|\\.)*\"|'(?:[^'\\\n]|\\.)*'|`[^`]*`")
# a call that draws a random sample from a list it is given
SAMPLER = r"(?:\brandom\.(?:sample|choices)|\b_\.sample(?:Size)?|\bsampleSize|\brand\.Perm)"
CONTINUES_BEFORE = re.compile(r"^\s*(?:[.)\]}?:+\-*/&|]|\?\.|\band\b|\bor\b)")
# `} else if n > cap {` starts a statement of its own: the block before it closed
ELSE_BLOCK = re.compile(r"^\s*\}\s*(?:else|catch|finally)\b")


def _names(spec: str) -> list[str]:
    """Names an assignment binds: `count, err`, `[row]`, `{ data, err }`, `{ c: total }` (the local names)."""
    spec = spec.strip()
    if spec[:1] in "[{":
        out = []
        for part in spec[1:-1].split(","):
            part = part.strip().lstrip(".")
            if not part:
                continue
            local = part.split(":")[-1].split("=")[0].strip()
            if re.fullmatch(r"[\w$]+", local):
                out.append(local)
        return out
    return [p.strip() for p in spec.split(",") if re.fullmatch(r"[\w$]+", p.strip())]


class Body:
    """A function's lines (comments blanked), numbered as in the file."""

    def __init__(self, fn, src: bytes, lang: str):
        self.fn, self.lang = fn, lang
        text = src[fn.sb:fn.eb].decode("utf-8", "replace")
        first = fn.start
        self.lines: dict[int, str] = {}
        for i, line in enumerate(text.split("\n")):
            stripped = line.lstrip()
            if stripped.startswith(("//", "#" if lang == "python" else "//", "*", "/*")):
                line = ""
            elif lang != "python":
                line = re.sub(r"\s//\s.*$", "", line)
            self.lines[first + i] = line
        self.first, self.last = first, first + len(text.split("\n")) - 1
        # the same lines with every string literal's text blanked: names are looked for in code only
        joined = STRINGS.sub(lambda m: m.group(0)[0] + re.sub(r"[^\n]", " ", m.group(0)[1:-1]) + m.group(0)[-1],
                             "\n".join(self.lines[i] for i in range(first, self.last + 1)))
        self.code = {first + i: ln for i, ln in enumerate(joined.split("\n"))}

    def head(self, line: int) -> int:
        """The line the statement holding `line` starts on: up while a line continues the one before it."""
        cur = line
        while cur > self.first:
            prev = cur - 1
            while prev > self.first and not self.lines.get(prev, "").strip():
                prev -= 1
            p, c = self.lines.get(prev, ""), self.lines.get(cur, "")
            block = self.lang == "python" and p.rstrip().endswith(":")     # `def f():`, `if x:` open a block
            if not block and not ELSE_BLOCK.match(c) and (CONTINUES_AFTER.search(p) or CONTINUES_BEFORE.match(c) or self._open_at(prev) > 0):
                cur = prev
                continue
            break
        return cur

    def _open_at(self, line: int) -> int:
        """Brackets left open at the end of `line`, counted from the statement start a few lines up (strings ignored)."""
        t = re.sub(r"\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'|`[^`]*`", "\"\"", self.lines.get(line, ""))
        return t.count("(") + t.count("[") + t.count("{") - t.count(")") - t.count("]") - t.count("}") \
            if not t.rstrip().endswith(("{", "}")) else 0

    def tail(self, line: int) -> int:
        """The last line of the statement starting at `line` (brackets closed)."""
        depth, cur = 0, line
        while cur <= self.last:
            t = re.sub(r"\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'|`[^`]*`", "\"\"", self.lines.get(cur, ""))
            depth += t.count("(") + t.count("[") - t.count(")") - t.count("]")
            if depth <= 0 and not CONTINUES_AFTER.search(t) and not CONTINUES_BEFORE.match(self.lines.get(cur + 1, "")):
                return cur
            cur += 1
        return self.last

    def text(self, a: int, b: int) -> str:
        return "\n".join(self.code.get(i, "") for i in range(a, b + 1))


def _assigned(body: Body, start: int) -> list[str] | None:
    """Names the statement starting on `start` assigns, None when it assigns nothing (an expression or a return)."""
    line = body.code.get(start, "")
    if re.match(r"^\s*(?:return|yield|if|for|while|elif|else|case|throw|await\s+[\w$.]+\s*\(\s*\)\s*;?\s*$)\b", line):
        return None
    if body.lang == "go":
        m = GO_ASSIGN.match(line)
    elif body.lang == "python":
        m = PY_ASSIGN.match(line)
    else:
        m = TS_ASSIGN.match(line) or TS_REASSIGN.match(line)
    if not m:
        return None
    return [n for n in _names(m.group(1)) if not _err(n)]


def _test_at(text: str, pos: int, name: str, max_n: int, count: bool = True) -> tuple[str, int] | None:
    """`exists` (n = 0) or `at_least` (n) when the mention of `name` at `pos` is a test against a small number. `count`:
    the result is a count (any accessor reaches it); else rows (only accessors that count or fetch them)."""
    v = re.escape(name)
    ACC = globals()["ACC"] if count else ACC_ROWS
    # the mention with what may wrap it before
    before = text[max(0, pos - 30):pos]
    after = text[pos:]
    m = re.match(rf"{v}{ACC}{STRIP_TAIL}\s*{CMP}\s*{LIT}\b", after)
    if m:
        op, lit = m.group(1), m.group(2)
        return _bound(op, lit, False, max_n)
    m = re.search(rf"\b{LIT}\s*{CMP}\s*{WRAP_OPEN}$", before)
    if m and re.match(rf"{v}{ACC}", after):
        return _bound(m.group(2), m.group(1), True, max_n)
    if re.search(r"(?:!\s*!?|\bnot\s+)(?:\(\s*)?$", before) and re.match(rf"{v}{ACC}(?:\s*\))?\s*(?:$|[)&|;:,]|\band\b|\bor\b|\?(?!\?|\.))", after):
        return ("exists", 0)
    if re.search(r"(?:\bif|\bwhile|\belif|&&|\|\||\band|\bor|\bBoolean\(|\bbool\()\s*\(?\s*$", before) and \
            re.match(rf"{v}{ACC}\s*(?:\)\s*)?(?:$|\{{|:|&&|\|\||\band\b|\bor\b|\))", after):
        return ("exists", 0)
    if re.match(rf"{v}\s+is\s+(?:not\s+)?None\b", after):
        return ("exists", 0)
    return None


def _bound(op: str, lit: str, flipped: bool, max_n: int) -> tuple[str, int] | None:
    if lit in ("nil", "None", "null", "undefined"):
        return ("exists", 0) if op in ("==", "===", "!=", "!==") else None
    n = int(lit)
    if flipped:
        op = {">": "<", "<": ">", ">=": "<=", "<=": ">="}.get(op, op)
    # the smallest count k for which the test changes its answer: `count > n` asks whether there are n + 1 rows
    k = {">": n + 1, ">=": n, "<": n, "<=": n + 1, "==": n + 1, "===": n + 1, "!=": n + 1, "!==": n + 1}[op]
    # `count == n` / `count != n`: a count capped at n + 1 rows (LIMIT n + 1) answers it as well
    if k <= 1:
        return ("exists", 0)
    if k - 1 > max_n:
        return None
    return ("at_least", k)


def follow(body: Body, start: int, end: int, seed: list[str], cfg: Settings, scan_from: int | None = None, count: bool = True) -> dict:
    """What the function does with the names in `seed`, assigned by the statement on lines start..end."""
    chain: dict[str, int] = {n: end for n in seed}
    uses: list[dict] = []
    todo = list(seed)
    seen: set[str] = set()
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        # the name itself, never a member of another value (`x.name`); a spread (`...name`) is the name
        rx = re.compile(rf"(?<![\w$])(?:(?<!\.)|(?<=\.\.\.)){re.escape(name)}\b(?!\s*:(?!=))")
        stop = False
        skip_to = 0
        for ln in range(chain[name] + 1 if scan_from is None else max(scan_from, chain[name] + 1), body.last + 1):
            if stop:
                break
            if ln <= skip_to:
                continue
            line = body.code.get(ln, "")
            raw = body.lines.get(ln, "").strip()[:120]
            if count is False and rx.search(line):
                # rows only reduced to numbers: a loop that tallies them, a distinct count, a sum (reductions.py)
                loop = R.loop_tally(body, ln, name)
                if loop is not None:
                    spec, skip_to = loop
                    uses.append({"use": "tally", "tallies": spec, "line": ln, "test": raw} if spec else {"use": "value", "line": ln, "test": raw})
                    continue
                if len(rx.findall(line)) == 1:
                    keys = R.distinct_at(body.lines.get(ln, ""), name)
                    if keys:
                        uses.append({"use": "distinct", "keys": keys, "line": ln, "test": raw})
                        continue
                    spec = R.inline_tally(body.lines.get(ln, ""), name)
                    if spec:
                        uses.append({"use": "tally", "tallies": spec, "line": ln, "test": raw})
                        continue
                    if re.match(rf"^\s*if\s*\(.*(?<![\w$.]){re.escape(name)}\s*\.\s*length\s*{CMP}.*\)\s*(?:break|continue)\s*;?\s*$", line):
                        # how many rows a page had, to stop a walk over pages: not a use of what they hold
                        uses.append({"use": "control", "line": ln, "test": raw})
                        continue
            # rows handed to a sampler (`ids = random.sample(ids, k)`): the code keeps a random share of them; what the
            # name stands for after it is the sample, not the statement's rows
            sm = re.search(rf"{SAMPLER}\s*\(\s*{re.escape(name)}\b", line)
            if sm and count is False:
                uses.append({"use": "sample", "line": ln, "test": raw})
                if re.match(rf"^\s*(?:(?:const|let|var)\s+)?{re.escape(name)}\s*(?::[^=]+)?=(?!=)", line):
                    stop = True
                continue
            if re.match(rf"^\s*(?:async\s+)?for\b.*(?:\bin|\bof|\brange)\s*\(?\s*{re.escape(name)}\b", line):
                # iterating the rows (`for x in rows:`, `for (const x of rows)`, `for _, x := range rows`) uses them
                uses.append({"use": "value", "line": ln, "test": raw})
                continue
            for m in rx.finditer(line):
                spec = R.filter_count(line[m.start():], name) if count is False and body.lang not in ("python", "go") else None
                if spec:
                    uses.append({"use": "tally", "tallies": spec, "line": ln, "test": raw})
                    continue
                if count is False and re.search(r"\blen\s*\(\s*$", line[:m.start()]) and re.match(rf"{re.escape(name)}\s*\)", line[m.start():]) \
                        or count is False and re.match(rf"{re.escape(name)}\s*\.\s*length\b(?!\s*{CMP})", line[m.start():]):
                    # `n = len(rows)`, `total: rows.length`: only how many rows there are (a comparison is a test above)
                    if not _test_at(line, m.start(), name, cfg.result_use_max_n, count):
                        uses.append({"use": "length", "line": ln, "test": raw})
                        continue
                # a redefinition of the name, `count := ...` or `const count = ...`, ends what it stood for; a declaration
                # that destructures it again (`const { data } = ...` in the next block) ends it for the rest of the function
                if re.match(r"^\s*(?:const|let|var)\s+[\[{]", line) and ln > chain[name] and name in (_assigned(body, ln) or []):
                    stop = True
                    break
                if re.match(rf"\s*(?:,\s*[\w$]+\s*)*(?::=|=(?![=>]))", line[m.end():]) and \
                        re.match(r"^\s*(?:(?:const|let|var)\s+)?[\w$,\s]*$", line[:m.start()]):
                    break
                got = _test_at(line, m.start(), name, cfg.result_use_max_n, count)
                if got:
                    uses.append({"use": got[0], "n": got[1], "line": ln, "test": raw})
                    continue
                if re.match(rf"{re.escape(name)}{ACC}\s*\.\s*Scan\s*\(", line[m.start():]):     # Go: row.Scan(&count)
                    if not count:
                        # a row's columns scanned out: a test of them is a test of a value, not of the row being there
                        uses.append({"use": "value", "line": ln, "test": raw})
                        continue
                    for out in re.findall(r"&\s*([A-Za-z_]\w*)", line[m.start():]):
                        if out not in chain:
                            chain[out] = ln
                            todo.append(out)
                    continue
                if re.search(r"\.\.\.\s*$", line[:m.start()]):
                    # spread into another list or object (`all = [...all, ...rows]`): every row is kept, not counted
                    uses.append({"use": "value", "line": ln, "test": raw})
                    continue
                st = body.head(ln)
                pa = R.promise_all(body, st, ln, m.start()) if body.lang != "python" and body.lang != "go" else None
                if pa is not None and re.fullmatch(rf"(?:await\s+)?{re.escape(name)}", pa[1]):
                    # `const [a, { data: b }] = await Promise.all([q1, name])`: what the element is bound to stands for it
                    for n2 in [n for n in _names(pa[0]) if not _err(n)]:
                        if n2 not in chain:
                            chain[n2] = body.tail(st)
                            todo.append(n2)
                    continue
                lhs = _assigned(body, st)
                if lhs and not re.search(rf"(?<![\w$.]){re.escape(name)}\b", body.lines.get(st, "").split("=", 1)[0]):
                    # handed on only when the right-hand side is the name itself (`n = rows`, `n = len(rows)`, `ids = rows\n.map`);
                    # a name that is one argument of another call (`other = await db...inArray(col, ids)`) is used there
                    rhs = body.text(st, body.tail(st)).split("=", 1)[-1]
                    if not re.match(rf"\s*>?\s*(?:await\s+|yield\*?\s+)?\(*\s*{WRAP_OPEN}\(*\s*{re.escape(name)}\b", rhs):
                        uses.append({"use": "value", "line": ln, "test": raw})
                        continue
                    for n2 in lhs:
                        if n2 not in chain:
                            chain[n2] = body.tail(st)
                            todo.append(n2)
                    continue
                if re.match(r"^\s*return\b", body.lines.get(st, "")):
                    if body.lang == "go" and not (re.search(r"(?:\breturn|,)\s*$", line[:m.start()])
                                                  and re.match(rf"{re.escape(name)}\s*(?:,|$|;|\}})", line[m.start():])):
                        # `return n == len(keys), nil`: what is handed on is computed from the count, not the count
                        uses.append({"use": "value", "line": ln, "test": raw})
                        continue
                    uses.append({"use": "returned", "line": ln, "test": raw})
                    continue
                uses.append({"use": "value", "line": ln, "test": raw})
    return _verdict(uses)


REDUCED = ("distinct", "tally")


LENGTH_COUNTER = {"to": "length", "keys": [], "agg": "count", "value": None, "when": None}


def _verdict(uses: list[dict]) -> dict:
    kinds = {u["use"] for u in uses}
    reduced = [u for u in uses if u["use"] in REDUCED]
    if reduced and "distinct" not in kinds and all(not t["keys"] for u in reduced for t in u["tallies"]):
        # several numbers over all of the rows (`rows.length`, `rows.filter(r => r.c).length`, a sum): one tally of counters
        counters: list[dict] = []
        for u in uses:
            for t in u["tallies"] if u["use"] == "tally" else [LENGTH_COUNTER] if u["use"] == "length" else []:
                if not any((c["agg"], c["value"], c["when"]) == (t["agg"], t["value"], t["when"]) for c in counters):
                    counters.append(t)
        merged = {**reduced[0], "tallies": counters}
        uses = [u for u in uses if u["use"] not in ("tally", "length")] + [merged]
        kinds, reduced = {u["use"] for u in uses}, [merged]
    if reduced and (len({repr((u["use"], u.get("keys"), u.get("tallies"))) for u in reduced}) > 1 or kinds & {"length", "sample"}):
        # two reductions, or a reduction beside a length or a sample: the rows feed more than one number
        return {"use": "value", **{k: v for k, v in reduced[-1].items() if k not in ("use", "keys", "tallies")}}
    if "value" in kinds:
        return {"use": "value", **next(u for u in uses if u["use"] == "value")}
    if "returned" in kinds:
        return {"use": "returned", **next(u for u in uses if u["use"] == "returned"),
                "tests": [u for u in uses if u["use"] in ("exists", "at_least")]}
    for only in ("sample", "length") + REDUCED:
        # rows that are only sampled, or only counted (a test beside it, `if not rows`, is answered by either form)
        if only in kinds:
            return {"use": only, **next(u for u in uses if u["use"] == only)}
    tests = [u for u in uses if u["use"] in ("exists", "at_least")]
    if tests:
        best = max(tests, key=lambda u: u["n"])
        return {"use": "at_least" if best["n"] > 1 else "exists", "n": best["n"] if best["n"] > 1 else 0,
                "line": tests[0]["line"], "test": tests[0]["test"]}
    return {"use": "unused"}


def at_statement(body: Body, line: int, cfg: Settings, call: str | None = None, count: bool = True) -> dict:
    """The use of the result of the statement on `line` (the site, or a call of `call` there)."""
    start = body.head(line)
    end = body.tail(start)
    stmt = body.text(start, end)
    acc = ACC if count else ACC_ROWS
    if call is not None:
        # a test written around the call itself: `(await repo.count(x)) > 0`, `!(yield* repo.has(x))`, `len(f(x)) == 0`
        for m in re.finditer(rf"(?<![\w$]){re.escape(call)}\s*\(", stmt):
            close = _close(stmt, m.end() - 1)
            if close < 0:
                continue
            rest = stmt[close + 1:]
            t = re.match(rf"(?:\s*\))*{acc}{STRIP_TAIL}\s*{CMP}\s*{LIT}\b", rest)
            if t:
                got = _bound(t.group(1), t.group(2), False, cfg.result_use_max_n)
                if got:
                    ln = start + stmt[:m.start()].count("\n")
                    return {"use": got[0], "n": got[1], "line": ln, "test": body.lines.get(ln, "").strip()[:120]}
            pre = stmt[max(0, m.start() - 60):m.start()]
            if re.search(r"(?:!\s*!?|\bnot\s+)\(?\s*(?:await\s+|yield\*?\s+)?\(?\s*[\w$.?]*\.?$", pre) or \
                    re.search(r"\b(?:if|elif|while)\s*\(?\s*(?:await\s+|yield\*?\s+)?[\w$.?]*\.?$", pre):
                ln = start + stmt[:m.start()].count("\n")
                tail = rest.lstrip()
                if not tail or tail[:1] in "){:" or tail.startswith(("&&", "||", "and", "or")):
                    return {"use": "exists", "n": 0, "line": ln, "test": body.lines.get(ln, "").strip()[:120]}
    if start == body.first and "=>" in body.code.get(start, "") and call is None:
        # an arrow function whose body is the expression: what the statement gives is what the function returns
        return {"use": "returned", "line": start, "test": body.lines.get(start, "").strip()[:120]}
    if body.lang == "go":
        got = _go_if_header(body, start, end, stmt, cfg, call, count)
        if got is not None:
            return got
    names = _assigned(body, start)
    if body.lang == "go" and call is None and not names and not re.match(r"^\s*return\b", body.code.get(start, "")):
        # `err := s.db.QueryRow(q).Scan(&count)`: the scan's out-parameters hold the result, not the names assigned
        outs = _scan_outs(stmt)
        if outs and not count:
            return {"use": "value", "line": start, "test": body.lines.get(start, "").strip()[:120]}
        if outs:
            got = follow(body, start, end, outs, cfg, count=count)
            if got["use"] == "unused":
                got["outer"] = outs     # a closure's scan into the enclosing function's names
            return got
    if call is None and body.lang not in ("python", "go"):
        text = body.code.get(line, "")
        pa = R.promise_all(body, start, line, len(text) - len(text.lstrip()))
        if pa is not None:
            # one element of `const [a, { data: b }] = await Promise.all([...])`: the name its place is bound to (an
            # element that goes on with `.then(...)` hands on something else)
            if re.search(r"\.\s*then\s*\(", pa[1]):
                return {"use": "value", "line": line, "test": body.lines.get(line, "").strip()[:120]}
            names = [n for n in _names(pa[0]) if not _err(n)]
    if names is None:
        if re.match(r"^\s*return\b", body.lines.get(start, "")):
            # `return <the statement> > 0`, or the result handed on as it is
            tail = stmt.split("return", 1)[1]
            t = re.search(rf"\)\s*{acc}{STRIP_TAIL}\s*{CMP}\s*{LIT}\b\s*[;,]?\s*$", tail)
            if t and call is None:
                got = _bound(t.group(1), t.group(2), False, cfg.result_use_max_n)
                if got:
                    return {"use": got[0], "n": got[1], "line": end, "test": body.lines.get(end, "").strip()[:120]}
            return {"use": "returned", "line": start, "test": body.lines.get(start, "").strip()[:120]}
        if re.match(r"^\s*(?:await\s+|yield\*?\s+)?[\w$.]+", body.lines.get(start, "")) and call is not None:
            return {"use": "unused"}
        return {"use": "value", "line": start, "test": body.lines.get(start, "").strip()[:120]}
    if not names:
        return {"use": "unused"}
    got = follow(body, start, end, names, cfg, count=count)
    line = body.code.get(start, "")
    if got["use"] == "unused" and ":=" not in line and not re.match(r"^\s*(?:export\s+)?(?:const|let|var)\b", line):
        # `count, err = f(...)` inside a closure: the names are the enclosing function's (followed there by the caller)
        got["outer"] = names
    return got


GO_IF_HEADER = re.compile(r"^\s*(?:\}\s*else\s+)?(?:if|switch)\s+([A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)\s*:=([^;{]*);([^{]*)\{?\s*$")


def _scan_outs(stmt: str) -> list[str]:
    """Out-parameters of a chained Go row scan (`.Scan(&a, &b)`), error names left out."""
    m = re.search(r"\.\s*Scan\s*\(", stmt)
    if not m:
        return []
    close = _close(stmt, m.end() - 1)
    args = stmt[m.end():close if close > 0 else len(stmt)]
    return [n for n in re.findall(r"&\s*([A-Za-z_]\w*)\s*(?=,|$)", args.strip()) if not _err(n)]


def _go_if_header(body: Body, start: int, end: int, stmt: str, cfg: Settings, call: str | None, count: bool) -> dict | None:
    """`if count, err := f(); err == nil && count == 0 {`: the names the header declares, tested in its condition and
    followed through the lines after it. None when the statement is not such a header around the read or the call."""
    m = GO_IF_HEADER.match(body.code.get(start, ""))
    if not m or (call is not None and not re.search(rf"(?<![\w$]){re.escape(call)}\s*\(", m.group(2))):
        return None
    names = [n for n in _names(m.group(1)) if not _err(n)]
    if not names:
        return None
    cond, ln = m.group(3), start
    raw = body.lines.get(ln, "").strip()[:120]
    uses = []
    for n in names:
        for mm in re.finditer(rf"(?<![\w$.]){re.escape(n)}\b", cond):
            got = _test_at(cond, mm.start(), n, cfg.result_use_max_n, count)
            uses.append({"use": got[0], "n": got[1], "line": ln, "test": raw} if got else {"use": "value", "line": ln, "test": raw})
    rest = follow(body, start, end, names, cfg, count=count)
    if rest["use"] != "unused":
        uses.append(rest)
    return _verdict(uses)


def _close(text: str, open_pos: int) -> int:
    depth = 0
    i = open_pos
    quote = ""
    while i < len(text):
        c = text[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = ""
        elif c in "\"'`":
            quote = c
        elif c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def annotate(root, ix, callers: dict[int, list[int]], sites: list[dict], settings=None) -> dict:
    """Set `result_use` on read sites whose result is handed somewhere a test can be found. Returns counts."""
    cfg = Settings.of(settings)
    out = {"sites_read": 0, "exists_only": 0, "uses_value": 0}
    if not cfg.result_use:
        return out
    from .origins import _read_source
    sources: dict[str, bytes | None] = {}
    bodies: dict[int, Body | None] = {}

    def body_of(fn) -> Body | None:
        if fn.id in bodies:
            return bodies[fn.id]
        b = None
        if fn.end - fn.start <= cfg.result_use_fn_lines and not fn.module:
            if fn.file not in sources:
                sources[fn.file] = _read_source(root, fn.file)
            src = sources[fn.file]
            if src is not None:
                b = Body(fn, src, fn.lang)
        bodies[fn.id] = b
        return b

    call_lines: dict[tuple[int, str], list[int]] = {}

    def calls_in(c, name: str) -> list[int]:
        key = (c.id, name)
        if key not in call_lines:
            b = body_of(c)
            rx = re.compile(rf"(?<![\w$]){re.escape(name)}\s*\(")
            # a definition of a function of that name (`func (s *S) Create(`, `def create(`) is not a call of it
            defn = re.compile(rf"(?:\bfunc\s*(?:\([^)]*\)\s*)?|\bdef\s+|\bfunction\s*\*?\s*){re.escape(name)}\s*\(")
            call_lines[key] = [ln for ln, t in b.code.items() if rx.search(t) and not defn.search(t)] if b is not None else []
        return call_lines[key]

    def use_in(f, ln: int, call: str | None, count: bool):
        """(use of the result at line `ln` of `f`, the function whose callers get it when it is returned). Names a
        closure assigns but does not declare are followed on in the function around it."""
        got = at_statement(body_of(f), ln, cfg, call=call, count=count)
        g = f
        while got.get("outer") and g.lex is not None and not g.lex.module:
            end, g = g.end, g.lex
            bl = body_of(g)
            if bl is None:
                break
            got = follow(bl, end, end, got["outer"], cfg, count=count)
        return got, g

    memo: dict[tuple, list[dict]] = {}

    def up(fn, hop: int, path: tuple, count: bool) -> list[dict]:
        """Uses of `fn`'s return value by its callers, following a caller that hands it on, up to the hop limit."""
        if hop > cfg.result_use_hops or fn.id in path:
            return []
        if (fn.id, count) in memo and hop == 1:
            return memo[(fn.id, count)]
        found: list[dict] = []
        # tests are skipped before the limit: a function with many tests would otherwise keep none of its real callers
        real = [ix.fns[cid] for cid in callers.get(fn.id, ()) if fn.test or not ix.fns[cid].test]
        for c in real[: cfg.result_use_callers]:
            b = body_of(c)
            if b is None:
                continue
            for ln in calls_in(c, fn.name):
                got, holder = use_in(c, ln, fn.name, count)
                entry = {"hop": hop, "file": c.file, "line": got.get("line") or ln, "call_line": ln, "function": c.symbol or c.name,
                         "use": got["use"], **({"n": got["n"]} if got.get("n") else {}), "test": got.get("test", ""),
                         **{k: got[k] for k in ("keys", "tallies") if got.get(k)}}
                if got["use"] == "returned":
                    above = up(holder, hop + 1, path + (fn.id,), count)
                    if above:
                        found += above
                        continue
                    entry["use"] = "returned_no_caller"
                found.append(entry)
        if hop == 1:
            memo[(fn.id, count)] = found
        return found

    for s in sites:
        if s.get("is_test") or s.get("kind") == "sql_file":
            continue
        returning = s.get("statement") in ("insert", "update", "delete") and RETURNING.search(s.get("sql") or "")
        if s.get("statement") != "select" and not returning:
            continue
        fn = ix.at_line(s["file"], s["line"])
        if fn is None or fn.module:
            continue
        b = body_of(fn)
        if b is None:
            continue
        if returning:
            # a write that returns rows: whether its callers use what the function hands back (the model RETURNING
            # filled, or the rows) decides whether batching it changes what they see (loopwrites.tradeoffs)
            rec = {"site": "returned", "callers": up(fn, 1, (), False), "returning": True}
            if rec["callers"]:
                rec["unused_only"] = all(u["use"] == "unused" for u in rec["callers"])
                s["result_use"] = rec
            continue
        out["sites_read"] += 1
        count = bool(COUNT_STATEMENT.match(s.get("sql") or ""))
        own, holder = use_in(fn, int(s["line"]), None, count)
        rec: dict = {"site": own["use"], "callers": []}
        if own["use"] in ("exists", "at_least", "sample", "length") + REDUCED:
            rec["callers"].append({"hop": 0, "file": s["file"], "line": own.get("line"), "function": fn.symbol or fn.name,
                                   "use": own["use"], **({"n": own["n"]} if own.get("n") else {}), "test": own.get("test", ""),
                                   **{k: own[k] for k in ("keys", "tallies") if own.get(k)}})
        elif own["use"] == "returned":
            rec["callers"] = up(holder, 1, (), count)
        else:
            continue
        if not rec["callers"]:
            continue
        dist = PRISMA_DISTINCT.search("\n".join(b.lines.get(i, "") for i in range(int(s["line"]), int(s.get("end_line") or s["line"]) + 1))) if not count else None
        if dist:
            # Prisma's `distinct: [...]` (applied after the read, not in the statement): what the code counts is the
            # distinct values, so a length is a distinct count, and nothing else is a reduction of the statement's rows
            keys = re.findall(r"[\"'](\w+)[\"']", dist.group(1))
            for u in rec["callers"]:
                if u["use"] == "length" and keys:
                    u["use"], u["keys"] = "distinct", keys
                elif u["use"] in REDUCED + ("length", "sample"):
                    u["use"] = "value"
        rec["exists_only"] = sum(1 for u in rec["callers"] if u["use"] in ("exists", "at_least"))
        rec["uses_value"] = sum(1 for u in rec["callers"] if u["use"] == "value")
        s["result_use"] = rec
        out["exists_only"] += 1 if rec["exists_only"] else 0
        out["uses_value"] += 1 if rec["uses_value"] else 0
    return out
