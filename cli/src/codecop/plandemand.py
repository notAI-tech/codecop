"""Plan repair, type demands (planrepair.py's rules for what its first rules leave): the server says a function or
operator needs another type than the assembled schema gives, and the column, JSON path or stand-in behind it takes
the type the code uses it as. The statement is never rewritten.

  demand   a ClickHouse type error names the function and the type it needs (`Argument 2 of function arrayFirst must be
           Array. Found Dynamic`, `Illegal type String of argument for aggregate function sum`, `... (condition) of
           function if`, `No operation greater between String and DateTime64(3)`): the error's own column when it names
           one; else each JSON path, column or stand-in inside that function's arguments (an alias in them is followed to
           the expression it names, twice at most) is tried in turn, the first after which the statement plans or fails
           otherwise is kept, the others built back. A JSON path gets a declared type in its column (`JSON(a.b Float64)`).
  literal  the statement's own literal the server cannot read as the column's guessed type (`tenant = 'global'` on a
           UUID column): the column is retyped to text, so the code's literal fits.

Both go through the Repairer (planrepair.py): every retype is checked against the statements that planned before, a
repair that does not help is undone, and the changed definitions are labelled as assembled.
"""

from __future__ import annotations

import re

from .planrepair import _bare, _group_end, columns_of, neutral, owner_tables

TRIES = 8           # candidates tried for one error: each is one EXPLAIN on empty tables

T = r"\w+(?:\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*\))?"         # a ClickHouse type with nested parentheses

ARRAY_FNS = ("arrayFirst", "arrayMap", "arrayFilter", "arrayExists", "arrayAll", "arraySort", "arrayJoin", "has", "hasAny",
             "length", "arrayElement", "arrayConcat", "arrayDistinct", "indexOf", "arraySum", "arrayCount")


def _want_array(fn: str, args: str) -> str:
    """Array(...) for a function's argument: of objects when a lambda reads `x.name` of its element, else of text."""
    lam = re.search(r"\b(\w+)\s*->", args)
    if lam and re.search(rf"\b{re.escape(lam.group(1))}\.[A-Za-z_]", args):
        return "Array(JSON)"
    return "Array(String)"


def parse(text: str) -> dict | None:
    """{fn, want, found, named, expr} from a ClickHouse type error, or None. `want` may be "array" (sized from the
    arguments); `named`: a column the error itself names; `expr`: the expression it names."""
    m = re.search(r"Argument \d+ of function (\w+) must be Array\. Found (\S+?) instead", text) or \
        re.search(r"(?:First|Second) argument for function '?(\w+)'? must be (?:an )?array[^.:]*?[.:]?\s*(?:Actual|got) '?(\w+)", text, re.I) or \
        re.search(r"Argument \d+ for function (\w+) must be an array but it has type (\w+)", text)
    if m:
        return {"fn": m.group(1), "want": "array", "found": m.group(2)}
    m = re.search(r"requires expression (\S+?) AS \w+ with Array or Map type\. Actual: (\w+)", text)
    if m:
        return {"fn": "", "want": "array", "found": m.group(2), "expr": m.group(1).replace("`", "")}
    m = re.search(r"Illegal type (\S+?) of argument of function (length|empty|notEmpty)\b", text)
    if m:
        found, fn = m.group(1), m.group(2)
        if found.startswith(("JSON", "Dynamic", "Variant", "String")) and not (fn != "length" and found == "String"):
            return {"fn": fn, "want": "array", "found": found}
        return {"fn": fn, "want": "String", "found": found}
    m = re.search(r"Illegal type (" + T + r") of argument for aggregate function (\w+)", text)
    if m and m.group(2) in ("sum", "avg", "min", "max", "sumIf", "avgIf", "quantile", "median", "stddevPop", "varPop"):
        return {"fn": m.group(2), "want": "Float64", "found": m.group(1)}
    m = re.search(r"Illegal type \(?(\w+)\)? of (?:first )?argument (?:\(condition\) )?of function (if|multiIf|not)\b", text)
    if m:
        return {"fn": m.group(2), "want": "Bool", "found": m.group(1)}
    m = re.search(r"to function '(\w+)'\. Expected: (DateTime64|DateTime|Date), got: (\w+)", text)
    if m:
        return {"fn": m.group(1), "want": {"DateTime64": "DateTime64(3)"}.get(m.group(2), m.group(2)), "found": m.group(3)}
    m = re.search(r"first argument for function (\w+) must be integer", text, re.I)
    if m:
        return {"fn": m.group(1), "want": "Int64", "found": ""}
    m = re.search(r"Illegal type (\w+) of first argument of function (\w+(?:OrNull|OrZero))", text)
    if m:
        return {"fn": m.group(2), "want": "String", "found": m.group(1)}
    m = re.search(r"Illegal type (\w+) of (?:first|second|third) argument of function (\w+)", text)
    if m and m.group(1) == "String" and m.group(2) in ("leftUTF8", "rightUTF8", "substring", "substringUTF8", "left", "right",
                                                        "repeat", "toStartOfInterval", "addDays", "addHours", "subtractDays"):
        return {"fn": m.group(2), "want": "Int64", "found": "String"}
    m = re.search(r"Illegal types (\w+) and (\w+) of arguments of function (\w+)", text)
    if m and "String" in (m.group(1), m.group(2)) and m.group(3) in ("intDiv", "modulo", "plus", "minus", "multiply", "divide"):
        return {"fn": m.group(3), "want": "Int64", "found": "String"}
    m = re.search(r"function JSONExtract\w* should be a string containing JSON.*?illegal type: (" + T + r").*?arguments (?:__table\d+\.)?(\w+) ", text, re.S)
    if m:
        return {"fn": "JSONExtract", "want": "String", "found": m.group(1), "named": m.group(2)}
    m = re.search(r"No operation \w+ between (" + T + r") and (" + T + r"): while executing function \w+ on arguments "
                  r"(?:\w+\()?(?:__table\d+\.)?(\w+)\)? (" + T + r")", text)
    if m:
        a, b, col, have = m.group(1), m.group(2), m.group(3), m.group(4)
        return {"fn": "", "want": b if have == a else a, "found": have, "named": col}
    m = re.search(r"function tupleElement must be Tuple.*?Actual (\w+)", text)
    if m:
        return {"fn": "tupleElement", "want": "JSON", "found": m.group(1)}
    if re.search(r"Variant/Dynamic are not allowed in GROUP BY keys", text):
        return {"fn": "GROUP BY", "want": "String", "found": "Dynamic"}
    m = re.search(r"Illegal type Tuple\(([^)]*Dynamic[^)]*)\) of argument of aggregate function (\w+)", text)
    if m:
        return {"fn": m.group(2), "want": "String", "found": "Dynamic"}
    return None


def _calls(sql: str, fn: str) -> list[str]:
    """The argument text of every call of `fn` in `sql` (GROUP BY: the grouping list)."""
    if fn == "GROUP BY":
        return [m.group(1) for m in re.finditer(r"\bGROUP BY\s+(.*?)(?=\bHAVING\b|\bORDER BY\b|\bLIMIT\b|\bSETTINGS\b|\)|$)", sql, re.I | re.S)]
    out = []
    for m in re.finditer(rf"(?<![\w.]){re.escape(fn)}\s*\(", sql, re.I):
        at = m.end() - 1
        out.append(sql[at + 1: _group_end(sql, at) - 1])
    return out


def _alias_expr(sql: str, name: str) -> list[str]:
    """The expressions `name` is the alias of (`expr AS name`), and the body of a CTE called `name`."""
    out = []
    for m in re.finditer(rf"\bAS\s+[`\"]?{re.escape(name)}[`\"]?(?![\w(])", sql, re.I):
        depth, i = 0, m.start() - 1
        while i >= 0:
            ch = sql[i]
            if ch == ")":
                depth += 1
            elif ch == "(":
                if depth == 0:
                    break
                depth -= 1
            elif depth == 0 and (ch == "," or re.match(r"(?i)SELECT\s|DISTINCT\s|WITH\s", sql[i:i + 9]) and not re.match(r"\w", sql[i - 1:i] or " ")):
                break
            i -= 1
        out.append(sql[i + 1: m.start()])
    for m in re.finditer(rf"\b{re.escape(name)}\s+AS\s*\(", sql, re.I):
        at = m.end() - 1
        out.append(sql[at: _group_end(sql, at)])
    return out


def _texts(sql: str, d: dict) -> list[str]:
    texts = [d["expr"]] if d.get("expr") else (_calls(sql, d["fn"]) if d.get("fn") else [])
    seen = set()
    for _ in range(2):          # aliases in the arguments, followed to what they name
        more = []
        for t in texts:
            for w in set(re.findall(r"(?<![\w.'{:])([A-Za-z_]\w*)\b(?!\s*\()", t)):
                if w.lower() not in seen:
                    seen.add(w.lower())
                    more += _alias_expr(sql, w)
        texts = texts + [x for x in more if x not in texts]
    return texts


def _found_fits(have: str, found: str) -> bool:
    if not found:
        return True
    h = re.sub(r"^(?:Nullable|LowCardinality)\((.*)\)$", r"\1", re.sub(r"^LowCardinality\((.*)\)$", r"\1", have or "").strip()).strip()
    f = re.sub(r"^(?:Nullable|LowCardinality)\((.*)\)$", r"\1", found)
    return h.split("(")[0].lower() == f.split("(")[0].lower()


def json_with_path(have: str, path: str, typ: str) -> str | None:
    """A JSON column's type with `path` declared as `typ` (`JSON` -> `JSON(path typ)`); None when not JSON."""
    h = (have or "").strip()
    m = re.match(r"(?i)(JSON|Object\('json'\))\s*(\((.*)\))?\s*$", h, re.S)
    if not m or m.group(1).lower() != "json":
        return None
    p = path if re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", path) else "`" + path.replace("`", "") + "`"
    items, depth, cur = [], 0, ""
    for ch in (m.group(3) or ""):
        if ch == "," and depth == 0:
            items.append(cur.strip())
            cur = ""
            continue
        depth += ch == "("
        depth -= ch == ")"
        cur += ch
    if cur.strip():
        items.append(cur.strip())
    items = [i for i in items if not re.match(rf"{re.escape(p)}\s", i)] + [f"{p} {typ}"]
    return "JSON(" + ", ".join(items) + ")"


def _plans_or_moves(fixer, cand: dict, error: str) -> bool:
    from .plangate import _first_line, _plan_sql
    try:
        fixer.sb.execute(_plan_sql(fixer.engine, cand.get("baseline_sql") or ""), cand.get("params") or {})
        return True
    except Exception as e:      # noqa: BLE001
        if type(e).__name__ != "QueryError":
            raise
        return _first_line(str(e)) != _first_line(error)


def _tables(fixer, cand: dict) -> list[str]:
    return [b for b in dict.fromkeys(fixer.key(t) for t in cand.get("tables") or []) if b in fixer.defs and b in fixer.built]


def _retype_named(fixer, cand: dict, col: str, typ: str, why: str) -> dict | None:
    owners = owner_tables(cand.get("baseline_sql") or "", fixer.engine, col) or []
    tables = [fixer.key(t) for t in owners if fixer.key(t) in fixer.defs] or _tables(fixer, cand)
    having = [b for b in dict.fromkeys(tables) if col.lower() in columns_of(fixer.defs[b])]
    for b in having:
        rep = fixer.retype_column(fixer.defs[b]["name"], col, typ, why)
        if rep:
            return rep
    return None


def demand(fixer, cand: dict, error: str) -> dict | None:
    """A ClickHouse type error: the column, JSON path or stand-in behind the function's argument takes the type it needs."""
    d = parse(error)
    if d is None:
        return None
    sql = cand.get("baseline_sql") or ""
    if d.get("named"):
        return _retype_named(fixer, cand, d["named"], d["want"], f"the code uses it as {d['want']}")
    texts = _texts(sql, d)
    if not texts:
        return None
    joined = " ".join(texts)
    want = _want_array(d["fn"], joined) if d["want"] == "array" else d["want"]
    tables = _tables(fixer, cand)
    found = d.get("found") or ""
    tries: list[tuple] = []
    # JSON paths (`col.a.b`, not a typed subcolumn `col.a.:T`) in a JSON column of the statement's tables
    if not found or found.startswith(("Dynamic", "Variant", "JSON", "Tuple")):
        for m in re.finditer(r"(?<![\w.])(?:(\w+)\.)?([A-Za-z_]\w*)\.([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)(?![\w(]|\.:|::)", joined):
            for col, path in ((m.group(2), m.group(3)), ) + (((m.group(1), m.group(2) + "." + m.group(3)),) if m.group(1) else ()):
                for b in tables:
                    have = columns_of(fixer.defs[b]).get((col or "").lower())
                    if have and json_with_path(have, path, want) and ("path", b, col, path) not in tries:
                        tries.append(("path", b, col, path))
    # columns of the statement's tables named in the arguments, of the type the server found
    words = list(dict.fromkeys(re.findall(r"(?<![\w'{:])([A-Za-z_]\w*)\b(?!\s*\()", joined)))
    for w in words:
        for b in tables:
            have = columns_of(fixer.defs[b]).get(w.lower())
            if have is not None and _found_fits(have, found) and not have.lower().startswith(want.lower()):
                tries.append(("column", b, w, ""))
    # stand-ins in the arguments
    for name, typ in re.findall(r"\{(\w+)\s*:\s*([^{}]+)\}", joined):
        if name in (cand.get("params") or {}) and _found_fits(typ, found or "String") and ("param", name) not in [t[:2] for t in tries]:
            tries.append(("param", name, typ.strip(), ""))
    for t in tries[:TRIES]:
        rep = _try(fixer, cand, error, t, want, d)
        if rep:
            return rep
    return None


def _try(fixer, cand: dict, error: str, t: tuple, want: str, d: dict) -> dict | None:
    why = f"{d['fn'] or 'the code'} uses it as {want}" if d.get("fn") else f"the code uses it as {want}"
    if t[0] == "param":
        name = t[1]
        value = neutral(want, "clickhouse")
        if value is None or want.startswith(("JSON", "Array(JSON")):
            return None
        before = (cand.get("baseline_sql"), dict(cand.get("params") or {}), list(cand.get("assumptions") or []))
        rep = fixer.stand_in(cand, name, want, value, f"{d['fn'] or 'the code'} needs a {want}")
        if rep and _plans_or_moves(fixer, cand, error):
            return rep
        cand["baseline_sql"], cand["params"], cand["assumptions"] = before
        return None
    kind, b, col, path = t
    have = columns_of(fixer.defs[b]).get(col.lower()) or ""
    if kind == "path":
        typ = json_with_path(have, path, want)
        rep = fixer.retype_column(fixer.defs[b]["name"], col, typ, f"{d['fn'] or 'the code'} uses its path {path} as {want}") if typ else None
    else:
        rep = fixer.retype_column(fixer.defs[b]["name"], col, want, why)
    if not rep:
        return None
    if _plans_or_moves(fixer, cand, error):
        if kind == "path":
            rep["path"] = path
        return rep
    fixer.undo(rep)
    return None


def _from_before(sql: str, at: int) -> str:
    got = list(re.finditer(r"\bFROM\s+([\w.`\"]+)", sql[:at], re.I))
    return got[-1].group(1).replace("`", "").replace('"', "") if got else ""


LIT_CH = (r"Cannot parse (?:uuid|UUID) ([^\s:]+)", r"while converting '([^']*)' to (\w+)", r"Cannot parse string '([^']*)' as (\w+)")
LIT_PG = r'invalid input syntax for type ([\w ]+): "([^"]*)"'


def literal(fixer, cand: dict, error: str) -> dict | None:
    """The statement's own literal the server cannot read as a column's assembled type: that column is retyped to text."""
    sql = cand.get("baseline_sql") or ""
    lit = ""
    if fixer.engine == "clickhouse":
        for rx in LIT_CH:
            m = re.search(rx, error)
            if m:
                lit = m.group(1)
                break
        text_type = "String"
    else:
        m = re.search(LIT_PG, error)
        lit = m.group(2) if m else ""
        text_type = "text"
    if not lit or any(str(v) == lit for v in (cand.get("params") or {}).values()) or f"'{lit}'" not in sql:
        return None
    named = re.search(r"on arguments (?:__table\d+\.)?(\w+) (?:UUID|Nullable\(UUID\)|U?Int\d+|Date\w*)", error)
    cols = [named.group(1)] if named else []
    q = re.escape(f"'{lit}'")
    near: dict[str, str] = {}
    for m in re.finditer(r"(?:([\w.`\"]+)\s*(?:=|!=|<>|<|>)\s*" + q + r"|" + q + r"\s*(?:=|!=|<>|<|>)\s*([\w.`\"]+)|([\w.`\"]+)\s+(?:NOT\s+)?IN\s*\(([^()]*)\))",
                         sql, re.I):
        if m.group(4) is not None and f"'{lit}'" not in m.group(4):
            continue
        ref = (m.group(1) or m.group(2) or m.group(3) or "").replace("`", "").replace('"', "")
        if ref and not ref[0].isdigit():
            cols.append(ref)
            near[ref] = near.get(ref) or _from_before(sql, m.start())
    for ref in dict.fromkeys(cols):
        parts = ref.split(".")
        col, qual = parts[-1], (parts[-2] if len(parts) > 1 else "")
        owners = owner_tables(sql, fixer.engine, col, qual) or []
        tables = [fixer.key(t) for t in owners if fixer.key(t) in fixer.defs]
        if not qual and near.get(ref) and fixer.key(near[ref]) in fixer.defs and (not tables or fixer.key(near[ref]) in tables):
            tables = [fixer.key(near[ref])]         # the table the nearest FROM before the literal reads
        tables = tables or _tables(fixer, cand)
        for b in dict.fromkeys(tables):
            if b not in fixer.built or col.lower() not in columns_of(fixer.defs[b]):
                continue
            rep = fixer.retype_column(fixer.defs[b]["name"], col, text_type, f"the code compares it with the literal '{lit[:40]}'")
            if rep:
                if _plans_or_moves(fixer, cand, error):
                    return rep
                fixer.undo(rep)
    return None
