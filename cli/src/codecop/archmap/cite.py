"""Checks of what a model said about a step, against the step's own lines.

A clause is supported when its names and literals are on the lines, the lines hold an operation of its kind
(`rules/arch_clauses.toml`), and a second read (a model that sees only the lines and the clause) says the lines do it.
A sentence is supported when it is one sentence of at most `clause_words` words, every code name in it is on the step,
every number in it is on the lines, and the second read says so. "Partly" fails.
"""

from __future__ import annotations

import json
import re

SQL_WORDS = {"not", "and", "or", "is", "null", "in", "true", "false", "sum", "count", "distinct", "avg", "min", "max",
             "coalesce", "round", "case", "when", "then", "else", "end", "as", "abs", "floor", "ceil", "like", "between",
             "asc", "desc", "length", "lower", "upper", "year", "month", "day", "date", "substr", "cast", "over",
             "exists", "first", "last", "nulls", "by", "from", "where", "per", "each", "row", "rows", "item", "items",
             "key", "value", "values", "empty", "zero", "map", "list", "set", "dict", "array", "object", "this", "self"}
NAME_RX = re.compile(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*")
STR_RX = re.compile(r"'([^']*)'|\"([^\"]*)\"")
NUM_RX = re.compile(r"(?<![\w.])\d+(?:\.\d+)?(?![\w])")


def _on(token: str, text: str) -> bool:
    return bool(re.search(rf"(?<![\w$]){re.escape(token)}(?![\w$])", text))


def names_on_lines(expr: str, code: str) -> list[str]:
    """Names and literals of `expr` that are not on the lines (empty: all there). A two-part name passes when each part
    is on the lines; SQL words are not names."""
    missing = []
    body = STR_RX.sub(" ", expr)
    for lit in STR_RX.findall(expr):
        v = lit[0] or lit[1]
        if v and v not in code:
            missing.append(repr(v))
    by_key = bool(re.search(r"\.(?:get|get_or_404|findUnique|findByPk|findById|find)\s*\(", code))
    for n in NAME_RX.findall(body):
        # a lookup by primary key (`Model.query.get(x)`, `findUnique(..)`) filters on `id` without writing it
        parts = [p for p in n.split(".") if p.lower() not in SQL_WORDS and not (by_key and p.lower() == "id")]
        if parts and not all(_on(p, code) for p in parts):
            missing.append(n)
    for num in NUM_RX.findall(body):
        if num not in ("0", "1") and not _on(num, code):
            missing.append(num)
    return missing


def op_on_lines(c: dict, code: str, ops: dict) -> bool:
    kind = c.get("c")
    if kind in ("setup", "passthrough"):
        return bool(re.search(r"=\s*(?:\{\s*\}|\[\s*\]|0\b|new\s+(?:Map|Set)\b|defaultdict|dict\(|set\(|list\(|None|null)|return\b|^\s*\w+,?\s*$", code, re.M))
    if kind == "measure":
        pats = ops["measure"].get(c.get("agg") or "expr") or ops["measure"]["expr"]
    else:
        pats = ops.get(kind) or []
    return any(re.search(p, code) for p in pats)


def check_clause(c: dict, code: str, ops: dict) -> list[str]:
    """Why the clause is not supported by its lines ([] when the parsed checks pass)."""
    why = []
    missing = names_on_lines(" ".join(str(c.get(k) or "") for k in ("expr", "agg_of")), code)
    if missing:
        why.append("not on the lines: " + ", ".join(missing[:4]))
    if not op_on_lines(c, code, ops):
        why.append(f"no {c.get('agg') or c.get('c')} operation on the lines")
    return why


def check_sentence(says: str, step_names: list[str], code: str, max_words: int) -> list[str]:
    why = []
    s = (says or "").strip()
    words = s.split()
    if not words:
        return ["empty"]
    if len(words) > max_words:
        why.append(f"{len(words)} words")
    if re.search(r"[.;!?]\s+\S", s):
        why.append("more than one sentence")
    known = set()
    for n in step_names:
        known |= {n, *n.split(".")}
    for tok in re.findall(r"`([^`]+)`|\b([a-z]+[A-Z]\w*|\w+_\w+|\w+\.\w+)\b", s):
        t = tok[0] or tok[1]
        parts = [p for p in re.split(r"[.()\s]", t) if p]
        if parts and not all(p in known or _on(p, code) for p in parts):
            why.append(f"names {t}, not on the step")
    for num in NUM_RX.findall(s):
        if not _on(num, code):
            why.append(f"number {num} not on the lines")
    return why


def null_words(expr: str, code: str) -> str:
    """`x IS [NOT] NULL` in a model's clause where the lines compare x strictly with undefined (and never with null):
    say what the code says, `x <> undefined` / `x = undefined` (absent, not null)."""
    def fix(mm):
        name, neg = mm.group(1), bool(mm.group(2))
        last = re.escape(name.split(".")[-1])
        strict = re.search(rf"{last}\s*{'!==' if neg else '==='}\s*undefined\b", code)
        null = re.search(rf"{last}\s*[!=]==?\s*null\b|{last}\s*[!=]=\s*undefined\b", code)
        return f"{name} {'<>' if neg else '='} undefined" if strict and not null else mm.group(0)
    return re.sub(r"([\w$.]+) IS (NOT )?NULL\b", fix, expr)


def truth_words(expr: str, code: str) -> str:
    """`x IS NULL` / `x IS NOT NULL` in a model's condition where the lines test x by truthiness (`!x`, `if (x)`, `x &&`)
    and never compare it with null or undefined: say what the code says, `NOT x` / `x` (zero, empty and false count
    as missing too)."""
    def fix(mm):
        name, neg = mm.group(1), bool(mm.group(2))
        last = re.escape(name.split(".")[-1])
        if re.search(rf"{last}\s*[!=]==?\s*(?:null|undefined)\b|(?:null|undefined)\s*[!=]==?\s*[\w$.]*{last}\b", code):
            return mm.group(0)
        if not neg and re.search(rf"!\s*(?:[\w$]+\??\.)*{last}(?![\w$.(\[])", code):
            return f"NOT {name}"
        if neg and re.search(rf"(?:\bif\s*\(\s*|&&\s*|\(\s*)(?:[\w$]+\??\.)*{last}\s*(?:\)|&&|\?(?![.?]))", code):
            return name
        return mm.group(0)
    return re.sub(r"([\w$.]+) IS (NOT )?NULL\b", fix, expr)


FIND_RX = re.compile(r"\.(find|findLast)\s*\(\s*(?:async\s*)?(?:\(|[\w$]+\s*=>)")
REDUCE_RX = re.compile(r"\.reduce\s*\(")


def exact_forms(clauses: list[dict], code: str) -> list[dict]:
    """Small exact things the lines settle, put on the model's clauses: a condition tested by truthiness (`NOT x`); the
    first (or last) match of an array `find` on its `where` (`first`), its `limit 1` then said by it; the start value of
    a `reduce` on its measure (`start`), the model's own `, starting at N` moved there."""
    from ..discover import outbound
    out = [dict(c) for c in clauses]
    for c in out:
        if c.get("c") in ("where", "when") and c.get("expr"):
            c["expr"] = truth_words(c["expr"], code)
    fm = FIND_RX.findall(code)
    found = [outbound._args(code, x.end() - len(x.group(0)) + x.group(0).index("(") + 1) for x in FIND_RX.finditer(code)]
    inside = " ".join(" ".join(a) for a in found)
    wheres = [c for c in out if c.get("c") == "where"]
    if len(set(fm)) == 1 and wheres and all(        # the condition is the find's own callback
            any(_on(n.split(".")[-1], inside) for n in NAME_RX.findall(STR_RX.sub(" ", c.get("expr") or ""))
                if n.split(".")[-1].lower() not in SQL_WORDS) for c in wheres):
        for c in wheres:
            c["first"] = "last" if fm[0] == "findLast" else "first"
        out = [c for c in out if not (c.get("c") == "limit" and
                                      re.fullmatch(r"(?:first|last|top)?\s*1|first|last", (c.get("expr") or "").strip(), re.I))]
    start = None
    rm = list(REDUCE_RX.finditer(code))
    if len(rm) == 1:
        args = outbound._args(code, rm[0].end())
        if len(args) >= 2 and re.fullmatch(r"-?\d+(?:\.\d+)?", args[-1].strip()):
            start = args[-1].strip()
    aggs = {c.get("agg") for c in out if c.get("c") == "measure"}
    keep = []
    for c in out:
        if c.get("c") == "measure" and c.get("expr"):
            sm = re.search(r",?\s*starting (?:at|from) (-?\d+(?:\.\d+)?)\s*$", c["expr"])
            if sm:
                c["expr"] = c["expr"][:sm.start()].strip()
                start = start or sm.group(1)
            if (c.get("agg") or "expr") == "expr" and re.match(r"Math\.(max|min)\s*\(", c["expr"]) and {"max", "min"} & aggs:
                continue        # the reduce's own step, said by the MAX or MIN measure
        keep.append(c)
    for c in keep:
        if start is not None and c.get("c") == "measure" and c.get("agg") in ("sum", "max", "min", "count") and \
                not (c.get("agg") in ("sum", "count") and float(start) == 0):
            c["start"] = start
    return keep


def claim_text(c: dict) -> str:
    """The claim as the second reader sees it: what the lines must do."""
    k, e = c.get("c"), c.get("expr", "")
    if k == "measure":
        agg = c.get("agg") or "expr"
        got = {"sum": f"adds up {e} (SUM)", "count": f"counts {e or 'items'} (COUNT)", "count_distinct": f"counts distinct {e}",
               "avg": f"averages {e}", "min": f"takes the smallest {e} (MIN)", "max": f"takes the largest {e} (MAX)"}.get(
            agg, f"computes {e}")
        if c.get("start") is not None:
            got += f", starting from {c['start']}"
        fb = re.search(r"(?:\?\?|\|\||COALESCE\([^{]*,)\s*\{([^{}]*)\}", e)
        if fb:
            keys = re.findall(r"([\w$]+)\s*:", fb.group(1))
            got += f" (the fallback object holds only {', '.join(keys)}; any other field is missing)"
        return got
    if k == "where" and c.get("first"):
        return f"keeps only the {c['first']} item where {e} (a find: one item at most)"
    if k in ("where", "when") and re.fullmatch(r"(?:NOT\s+)?[\w$.]+", e or ""):
        return ("keeps only the items where" if k == "where" else "takes this branch when") + \
            f" {e} (a truthiness test: zero, empty, false and missing count as false)"
    return {"where": f"keeps only the items where {e} (the others are skipped)", "per": f"keeps one result per {e} (GROUP BY)",
            "when": f"takes this branch when {e}",
            "order": f"sorts by {e}", "limit": f"keeps only {e}", "from": f"goes over {e}",
            "setup": f"starts {e or 'the result'} empty or at zero"}.get(k, f"{k} {e}")


READER_PROMPT = """You check claims about code. Each item has numbered code lines and one claim about what those lines
do. Answer only from the lines shown (names defined elsewhere may be assumed to be what their names say).
- supported: the lines do exactly this, including direction (keep vs skip, NOT, < vs >, which value is added);
- partly: the lines do this only in part, or the claim misses a condition on these lines that changes the result;
- no: the lines do not do this.
Return one answer per item id."""

READER_SCHEMA = {"type": "object", "properties": {"answers": {"type": "array", "items": {"type": "object", "properties": {
    "id": {"type": "string"}, "verdict": {"type": "string", "enum": ["supported", "partly", "no"]},
    "why": {"type": "string"}}, "required": ["id", "verdict"]}}}, "required": ["answers"]}


def reader_prompt(items: list[dict]) -> str:
    """items: {id, lines: "n: code" text, claim}."""
    return READER_PROMPT + "\n\nDo not use any tool. Items (JSON):\n" + json.dumps(items, ensure_ascii=False, indent=0)
