"""next_number: "last number + 1". The code reads the highest value of a column (an aggregate `max`, or the last row by
`ORDER BY <col> DESC LIMIT 1`), adds one and writes a row with it; or a BEFORE INSERT trigger does the same (`SELECT
max(..) + 1 INTO v ...; NEW.col := .. v ..`). Two creates at once read the same last number: with a unique key on the
column one of them fails, without one two rows share the number.

next_number_cliff: two places where the same code breaks with no concurrency at all, once the numbers reach a size.
A text column read in text order (`'X-99999'` sorts above `'X-100000'`, so every create after it computes the same
number again), and SQL `lpad(n, w)`, which cuts a number longer than w digits (the 10^w-th number becomes an earlier one).

The rule (free): the read's function adds one after it (`+ 1`), and the column is written: by a write of the same
table in the same function, or the function's result is assigned to the column (`order.number = next_number()`) where
the table is written. Not a candidate when an advisory lock, LOCK TABLE, a sequence or a lock on another table's row (a
counter) is taken, the code retries on the unique error in a loop, or the column has no unique key and its name does
not say it is a number.

The scenario (PostgreSQL): sessions create rows at once, each reading the last number by the repository's own read (or
its trigger, created in the sandbox as written), `check_gap_ms` to the write; failed creates (unique errors) and rows
sharing a number are counted. Two fixes measured, neither chosen: a sequence (`nextval`), and a counter row raised and
read in one statement (`UPDATE .. SET n = n + 1 RETURNING n`). The cliff: the table seeded up to the size where it
breaks, then `cliff_creates` creates one at a time; the fix is a sequence started past the current highest number (and
`lpad` that never cuts).
"""

from __future__ import annotations

import itertools
import re
from pathlib import Path

from sqlglot import exp

from .bind import Unbound, analyze, default_value, definition, literal, named, parse, quote, unique_expr
from .check_insert import CAUGHT, _fresh_value, unique_sets, values_named
from .schedule import Program

PLUS_ONE = re.compile(r"\+\s*1\b(?!\.)|\+=\s*1\b", re.I)
GUARD = re.compile(r"\bpg_(?:try_)?advisory(?:_xact)?_lock\b|advisory_?lock|\bLOCK\s+TABLE\b|\bGET_LOCK\s*\(|acquire_?lock|withLock|"
                   r"\bnextval\s*\(|\bsequence\s*\(", re.I)
ROW_LOCK = re.compile(r"select_for_update|\bFOR\s+(?:NO\s+KEY\s+)?UPDATE\b|\.forUpdate\s*\(|lock\s*:\s*['\"]?(?:pessimistic|update)", re.I)
LOOP = re.compile(r"\bretr(?:y|ies)\b|\bfor\s+\w+\s+in\s+range\s*\(|\bwhile\b|\bfor\s*\(", re.I)
# a column whose name says it is a number for people to read (without a unique key, a shared one is still wrong)
NUMBERISH = re.compile(r"(?:number|_no$|^no$|num$|code$|_ref$|reference|serial|invoice|receipt|ticket)", re.I)
PAD = [re.compile(p) for p in (r":0(\d+)d\b", r"%0(\d+)d", r"\.zfill\(\s*(\d+)", r"padStart\(\s*(\d+)\s*,\s*['\"]0",
                                r"rjust\(\s*(\d+)\s*,\s*['\"]0", r"\{:0(\d+)\}")]
FUNC = re.compile(r"CREATE\s+(?:OR\s+REPLACE\s+)?FUNCTION\s+([\w.\"]+)\s*\(\s*\)\s*RETURNS\s+TRIGGER\b.*?(\$\w*\$)(.*?)\2(?:\s*LANGUAGE\s+\w+)?", re.I | re.S)
TRIGGER = re.compile(r"CREATE\s+(?:OR\s+REPLACE\s+)?TRIGGER\s+\S+\s+BEFORE\s+INSERT\b[^;]*?\bON\s+([\w.\"]+)[^;]*?EXECUTE\s+(?:FUNCTION|PROCEDURE)\s+([\w.\"]+)\s*\([^)]*\)",
                     re.I | re.S)
TRIGGER_READ = re.compile(r"SELECT\b((?:(?!;).)*?\bmax\s*\((?:(?!;).)*?)\bINTO\s+(\w+)\s+FROM\s+([\w.\"]+)(?:(?!;).)*;", re.I | re.S)
PREFIX = "CC-"
SEQ, COUNTER = "codecop_next_number", "codecop_counter"
UPDATE_ROWS = 10_000_000           # rows waiting for a number start here: past any row seeded up to a cliff


def _pg(sql: str) -> str:
    """Django's translation writes REGEXP_LIKE(a, b); PostgreSQL's form is `a ~ b`."""
    return re.sub(r"\bREGEXP_LIKE\s*\(\s*([\w.\"]+)\s*,\s*", r"(\1 ~ ", sql or "", flags=re.I)


def last_read(sql: str) -> dict | None:
    """{column, text_order, form} when the statement reads the highest value of a column: `SELECT max(<col or an
    expression of it>) ..` or `.. ORDER BY <col> DESC LIMIT 1`."""
    try:
        tree = parse(_pg(named(values_named(sql, {}))[0]), "postgres")
    except Unbound:
        return None
    if not isinstance(tree, exp.Select) or not tree.expressions:
        return None
    mx = tree.expressions[0].find(exp.Max)
    if mx is not None and len(tree.expressions) == 1:
        col = mx.this.find(exp.Column) if not isinstance(mx.this, exp.Column) else mx.this
        if col is not None:
            return {"column": col.name, "text_order": isinstance(mx.this, exp.Column), "form": "max"}
    order = tree.args.get("order")
    lim = tree.args.get("limit")
    if order is None or lim is None or not re.search(r"\bLIMIT\s+1\b", tree.sql(dialect="postgres"), re.I):
        return None
    first = order.expressions[0] if order.expressions else None
    # the last row's own number: the column ordered on is one the read returns (or every column)
    returned = {c.name.lower() for e in tree.expressions for c in ([e] if isinstance(e, exp.Column) else e.find_all(exp.Column))}
    if isinstance(first, exp.Ordered) and first.args.get("desc") and isinstance(first.this, exp.Column) \
            and (first.this.name.lower() in returned or any(isinstance(e, exp.Star) or e.find(exp.Star) for e in tree.expressions)):
        return {"column": first.this.name, "text_order": True, "form": "last"}
    return None


def _written(q: dict, col: str) -> bool:
    sql = q.get("sql") or ""
    st = (q.get("statement") or "").lower()
    if st == "insert":
        head = re.split(r"\bVALUES\b|\bSELECT\b", sql, maxsplit=1, flags=re.I)[0]
    elif st == "update":
        m = re.search(r"\bSET\b(.*?)(?:\bWHERE\b|$)", sql, re.I | re.S)
        head = m.group(1) if m else ""
    else:
        return False
    head = re.sub(r"«[^»]*»", " ", head)          # an ORM's «expression» names no column of its own
    return bool(re.search(rf"(?<![\w.]){re.escape(col)}\b|\.{re.escape(col)}\b", head, re.I))


def _width(lines: list[str]) -> int:
    for ln in lines:
        for p in PAD:
            m = p.search(ln)
            if m:
                return int(m.group(1))
    return 0


def _lpads(text: str) -> list[tuple[int, int, list[str]]]:
    """(start, end, args) of every `lpad(..)` call in the text, arguments split at depth 0."""
    out = []
    for m in re.finditer(r"\blpad\s*\(", text, re.I):
        depth, args, cur, i = 1, [], [], m.end()
        while i < len(text) and depth:
            ch = text[i]
            depth += {"(": 1, ")": -1}.get(ch, 0)
            if depth and ch == "," and depth == 1:
                args.append("".join(cur).strip())
                cur = []
            elif depth:
                cur.append(ch)
            i += 1
        args.append("".join(cur).strip())
        out.append((m.start(), i, args))
    return out


def _model_names(q: dict, table: str) -> set[str]:
    m = str((q.get("orm") or {}).get("model_or_table") or "").split(".")[-1]
    return {x.lower() for x in (m, table) if x}


def _guarded(lines: list[str], names: set[str], own_read: set[str] = frozenset(), parent_locks: bool = True) -> str:
    """The guard the lines take, '' for none: a lock that serialises the creates (a row lock on the rows of the
    numbered table itself does not, nor a FOR UPDATE on the last-number read itself: two creates lock the same last row
    in turn and both compute the same next number, and the first create has no row to lock), a sequence, or a retry
    loop on the unique error. `parent_locks` False: a row lock of another table is no guard either (the number is not
    scoped to that row)."""
    for ln in lines:
        if GUARD.search(ln):
            return "locked"
        if ROW_LOCK.search(ln) and parent_locks and ln not in own_read and not any(n in ln.lower() for n in names):
            return "locked"
    if any(CAUGHT.search(ln) for ln in lines) and any(LOOP.search(ln) for ln in lines):
        return "retried"
    return ""


def candidates(idx, inventory: dict, blocks: list[dict], src, catalog: dict | None, make, counts: dict) -> list[dict]:
    """Rule candidates (`idx` rules.Index, `src` rules._Source, `make` rules.candidate)."""
    from . import shapes
    from .rules import bare, lock_of, step_of
    out: list[dict] = []

    def bump(k: str) -> None:
        counts[k] = counts.get(k, 0) + 1

    def fn_of(file: str, line: int, lang: str) -> dict | None:
        key = (file, lang)
        if key not in src.funcs:
            src.funcs[key] = shapes.functions(src.lines(file), lang)
        return shapes.enclosing(src.funcs[key], line - 1)

    writes_of: dict[str, list[dict]] = {}
    for q in idx.sites:
        if (q.get("statement") or "") in ("insert", "update"):
            writes_of.setdefault(bare((q.get("writes") or q.get("tables") or [""])[0]), []).append(q)

    def in_tx(file: str, line: int) -> bool:
        return any(b["file"] == file and int(b["line"]) <= line <= int(b.get("end_line") or b["line"]) for b in blocks)

    for r in idx.sites:
        # a FOR UPDATE on the last row does not serialise the creates (_guarded): such a read is a candidate too
        if (r.get("statement") or "") != "select" or (r.get("engine") or "") not in ("postgres", "") \
                or lock_of(r.get("sql") or "") not in ("", "for_update", "for_share"):
            continue
        lr = last_read(r.get("sql") or "")
        if not lr or not r.get("symbol"):
            continue
        T, C = bare((r.get("tables") or [""])[0]), lr["column"]
        lang = r.get("language") or ""
        lines = src.lines(r["file"])
        f = fn_of(r["file"], int(r["line"]), lang)
        if not lines or f is None:
            continue
        body_after = lines[int(r["line"]) - 1:f["end"] + 1]
        names = _model_names(r, T)
        same = next((w for w in idx.of_function(r["file"], r["symbol"]) if (w.get("line") or 0) > r["line"] and _written(w, C)
                     and bare((w.get("writes") or w.get("tables") or [""])[0]) == T), None)
        caller_lines: list[str] = []
        where = None
        if same is not None:
            if not any(PLUS_ONE.search(ln) for ln in lines[int(r["line"]) - 1:int(same["line"])]):
                bump("next_number_no_plus_one")
                continue
            w, at = same, (r["file"], int(same["line"]))
        else:
            if not any(PLUS_ONE.search(ln) for ln in body_after):
                bump("next_number_no_plus_one")
                continue
            short = f["name"]
            assign = re.compile(rf"(?<![\w]){re.escape(C)}\s*=(?!=)\s*(?:await\s+)?(?:[\w.]+\.)?{re.escape(short)}\s*\(", re.I)
            # the caller: the read's file, the table's writers, then every file with a statement (a service layer)
            files = list(dict.fromkeys([r["file"]] + [q["file"] for q in writes_of.get(T, [])] + [q["file"] for q in idx.sites]))
            for file in files:
                for i, ln in enumerate(src.lines(file)):
                    if assign.search(ln):
                        where = (file, i + 1)
                        break
                if where:
                    break
            anywhere = [q for q in writes_of.get(T, []) if (q.get("statement") or "") == "insert" and _written(q, C)]
            if where is None and anywhere and re.fullmatch(rf"(?:next|generate|new|allocate|mint|get_next|reserve)_?{re.escape(C.replace('_', ''))}",
                                                           short.replace("_", "").lower().replace("getnext", "next"), re.I):
                # the helper is named for the column (next_batch_number for batch_number) and the table is inserted with it
                where = (anywhere[0]["file"], int(anywhere[0]["line"]))
            if where is None:
                bump("next_number_no_write")
                continue
            cf = fn_of(where[0], where[1], lang)
            cl = src.lines(where[0])
            caller_lines = cl[cf["start"]:cf["end"] + 1] if cf else [cl[where[1] - 1]]
            later = [q for q in writes_of.get(T, []) if q["file"] == where[0] and cf and where[1] < int(q.get("line") or 0) <= cf["end"] + 1
                     and _written(q, C)]
            w = (sorted(later, key=lambda q: q["line"]) or anywhere or [None])[0]
            if w is None:
                bump("next_number_no_write")
                continue
            at = where
        own = lines[f["start"]:f["end"] + 1] + caller_lines
        # a helper of the same file called there that takes the lock (`_state()  # select_for_update of a singleton`)
        helpers = {g["name"]: g for g in src.funcs.get((r["file"], lang)) or [] if g["name"] != f["name"]}
        if same is None and where:
            helpers.update({g["name"]: g for g in src.funcs.get((where[0], lang)) or []})
        called = {m.group(1) for ln in own for m in re.finditer(r"(?<![\w])(\w+)\s*\(", ln)} & set(helpers)
        hl = src.lines(where[0]) if same is None and where else lines
        for name in called:
            g = helpers[name]
            own = own + (lines if g in (src.funcs.get((r["file"], lang)) or []) else hl)[g["start"]:g["end"] + 1]
        guard = _guarded(own, names, set(lines[int(r["line"]) - 1:int(r.get("end_line") or r["line"])]))
        if guard:
            bump(f"already_safe.next_number_{guard}")
            continue
        d = definition(T, inventory, catalog, "postgres") or {}
        col = next((c for c in d.get("columns") or [] if c["name"].lower() == C.lower()), None)
        if col is None or col["family"] not in ("int", "text") or col.get("pk") and (col.get("default") or re.search(r"serial|identity", col.get("type") or "", re.I)):
            bump("next_number_not_a_number_column")      # a key the database fills is not computed by the code
            continue
        key = next((sorted(u) for u in unique_sets(T, inventory, catalog, d.get("create_sql") or "") if C.lower() in u), None)
        if key is None and not NUMBERISH.search(C):
            bump("next_number_not_unique_not_a_number")
            continue
        width = _width(body_after)
        write = (w.get("statement") or "insert").lower()
        base = dict(file=r["file"], line=r["line"], symbol=r["symbol"], engine="postgres", site=None, form="code", read_sql=r.get("sql"),
                    column=C, family=col["family"], width=width, unique=key or [], write=write, write_site=w.get("id"),
                    write_at=f"{at[0]}:{at[1]}", in_tx=in_tx(at[0], at[1]) or in_tx(r["file"], int(r["line"])), tables=[T],
                    origin_site=r.get("id"), steps=[step_of(r), {"line": None, "op": "other", "what": "plus one"}, step_of(w)])
        how = f"reads the highest {T}.{C} and writes it plus one" + (f" ({at[0]}:{at[1]})" if same is None else "")
        out.append(make("next_number", text=f"{r.get('sql')}|{C}", why=how + ("; a unique key on it" if key else "; no unique key on it"), **base))
        if lr["text_order"] and col["family"] == "text":
            w1 = max(width, 1)
            out.append(make("next_number_cliff", text=f"{r.get('sql')}|{C}|text", how=f"past …{'9' * w1} (text order)",
                            why=f"reads the highest {T}.{C} in text order: a number with more than {w1} digit{'s' if w1 > 1 else ''} sorts below "
                                f"the last {w1}-digit one, so every later create computes the same number",
                            cliff={"kind": "text_order", "width": w1}, **base))
    out += _helper_candidates(inventory, src, catalog, make, counts, writes_of, in_tx)
    out += _trigger_candidates(idx, inventory, catalog, make, counts)
    return out


# a Django helper handed the model and the number field: `model.objects[.select_for_update()].filter(**{f"{field}__startswith":
# prefix}).order_by(f"-{field}").first()`, then the last number + 1. Discovery cannot name its table (the model is a
# parameter); each call `helper(Invoice, .., "invoice_number")` names one.
PY_DEF = re.compile(r"^\s*(?:async\s+)?def\s+(\w+)\s*\(")
SKIP_DIRS = re.compile(r"/(?:\.venv|venv|node_modules|site-packages|\.git|migrations|tests?)/")


def _py_files(src) -> list[str]:
    if not hasattr(src, "_py_files"):
        root = Path(src.root)
        try:
            src._py_files = sorted(str(p.relative_to(root)) for p in root.rglob("*.py") if not SKIP_DIRS.search("/" + str(p.relative_to(root))))
        except OSError:
            src._py_files = []
    return src._py_files


def _args(text: str) -> list[str]:
    """The arguments of the call whose `(` text starts after, split at depth 0, up to its `)`."""
    depth, cur, out = 1, [], []
    for ch in text:
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
            if depth == 0:
                break
        if ch == "," and depth == 1:
            out.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    out.append("".join(cur).strip())
    return [a for a in out if a]


def _helper_candidates(inventory: dict, src, catalog: dict | None, make, counts: dict, writes_of: dict, in_tx) -> list[dict]:
    from . import shapes
    from .rules import bare
    helpers = []
    for file in _py_files(src):
        lines = src.lines(file)
        text = "\n".join(lines)
        if ".objects" not in text or "order_by(" not in text or not PLUS_ONE.search(text):
            continue
        for f in shapes.functions(lines, "python"):
            body = lines[f["start"]:f["end"] + 1]
            joined = "\n".join(re.sub(r"\s#[^'\"\n]*$", "", ln) for ln in body)      # a `# type: ignore` inside the chain
            m = PY_DEF.match(body[0])
            if not m:
                continue
            sig = joined[m.end():joined.find(")", m.end()) if ")" in joined[m.end():] else len(joined)]
            params = [re.split(r"[:=]", p)[0].strip().lstrip("*") for p in _args(sig + ")")]
            params = [p for p in params if p and p not in ("self", "cls")]
            rd = re.search(r"\b(\w+)\.objects\b((?:\s*\.\s*\w+\([^()]*(?:\([^()]*\)[^()]*)*\))*?)\s*\.\s*order_by\(\s*f?['\"]-\{?(\w+)\}?['\"]\s*\)"
                           r"\s*\.\s*first\(\s*\)", joined, re.S)
            if not rd or rd.group(1) not in params or not PLUS_ONE.search(joined[rd.end():]):
                continue
            chain, fld = rd.group(2), rd.group(3)
            if re.sub(r"\.\s*(?:select_for_update|filter)\([^()]*(?:\([^()]*\)[^()]*)*\)|\s", "", chain):
                continue                    # another call in the chain (a values(), an exclude()): not this shape
            filt = re.findall(r"\.\s*filter\(([^()]*(?:\([^()]*\)[^()]*)*)\)", chain)
            prefix = None
            for a in filt:
                pm = re.fullmatch(r"\s*\*\*\s*\{\s*f?['\"]\{?(\w+)\}?__startswith['\"]\s*:\s*(\w+)\s*\}\s*", a)
                if not pm or (pm.group(1) != fld and fld in params):
                    prefix = False
                    break
                prefix = pm.group(2)
            if prefix is False:
                counts["next_number_helper_filter_not_read"] = counts.get("next_number_helper_filter_not_read", 0) + 1
                continue
            line = f["start"] + joined[:rd.start()].count("\n") + 1
            helpers.append({"file": file, "name": f["name"], "params": params, "model": params.index(rd.group(1)),
                            "field": params.index(fld) if fld in params else None, "column": None if fld in params else fld,
                            "lock": "select_for_update" in chain, "prefix": prefix, "line": line,
                            "end_line": f["start"] + joined[:rd.end()].count("\n") + 1, "body": body})
    if not helpers:
        return []
    models = {}
    for t in (inventory or {}).get("tables") or []:
        mdl = str(((t.get("orm") or {}).get("model")) or "")
        if mdl and " " not in mdl:
            models.setdefault(mdl.split(".")[-1], []).append(t["name"])
    out = []
    for h in helpers:
        call = re.compile(rf"(?<![\w.]){re.escape(h['name'])}\s*\(")
        for file in _py_files(src):
            lines = src.lines(file)
            for i, ln in enumerate(lines):
                cm = call.search(ln)
                if not cm or PY_DEF.match(ln):
                    continue
                args = _args(ln[cm.end():] + "\n" + "\n".join(lines[i + 1:i + 8]))
                pos = [a for a in args if not re.match(r"\w+\s*=(?!=)", a)]
                kw = {k.strip(): v.strip() for k, v in (a.split("=", 1) for a in args if re.match(r"\w+\s*=(?!=)", a))}
                pick = lambda k: pos[k] if k is not None and k < len(pos) else kw.get(h["params"][k]) if k is not None else None  # noqa: E731
                model = (pick(h["model"]) or "").split(".")[-1]
                col = h["column"] or (pick(h["field"]) or "").strip("'\"")
                tables = models.get(model) or []
                if len(tables) != 1 or not re.fullmatch(r"\w+", col or ""):
                    counts["next_number_helper_model_not_resolved"] = counts.get("next_number_helper_model_not_resolved", 0) + 1
                    continue
                T = bare(tables[0])
                anywhere = [q for q in writes_of.get(T, []) if (q.get("statement") or "") == "insert" and _written(q, col)]
                if not anywhere:
                    counts["next_number_no_write"] = counts.get("next_number_no_write", 0) + 1
                    continue
                cf = shapes.enclosing(shapes.functions(lines, "python"), i)
                caller = lines[cf["start"]:cf["end"] + 1] if cf else [ln]
                own_read = set(src.lines(h["file"])[h["line"] - 1:h["end_line"]])
                # the read is filtered by the prefix only: a lock of another table's row does not serialise these creates
                guard = _guarded(h["body"] + caller, {model.lower(), T}, own_read, parent_locks=False)
                if guard:
                    counts[f"already_safe.next_number_{guard}"] = counts.get(f"already_safe.next_number_{guard}", 0) + 1
                    continue
                d = definition(T, inventory, catalog, "postgres") or {}
                c = next((x for x in d.get("columns") or [] if x["name"].lower() == col.lower()), None)
                if c is None or c["family"] not in ("int", "text"):
                    counts["next_number_not_a_number_column"] = counts.get("next_number_not_a_number_column", 0) + 1
                    continue
                key = next((sorted(u) for u in unique_sets(T, inventory, catalog, d.get("create_sql") or "") if col.lower() in u), None)
                if key is None and not NUMBERISH.search(col):
                    counts["next_number_not_unique_not_a_number"] = counts.get("next_number_not_unique_not_a_number", 0) + 1
                    continue
                where = f' WHERE "{T}"."{col}" LIKE «{h["prefix"]}»' if h["prefix"] else ""
                read_sql = f'SELECT "{T}"."{col}" FROM "{T}"{where} ORDER BY "{T}"."{col}" DESC LIMIT 1' + (" FOR UPDATE" if h["lock"] else "")
                w = anywhere[0]
                width = _width(h["body"])
                sym = cf["name"] if cf else ""
                base = dict(file=file, line=i + 1, symbol=sym, engine="postgres", site=None, form="code", read_sql=read_sql, column=col,
                            family=c["family"], width=width, unique=key or [], write="insert", write_site=w.get("id"),
                            write_at=f"{w['file']}:{w['line']}", in_tx=in_tx(file, i + 1), tables=[T], origin_site=None,
                            helper=f"{h['file']}:{h['line']}",
                            steps=[{"line": h["line"], "op": "select", "table": T, "lock": "for_update" if h["lock"] else "", "sql": read_sql},
                                   {"line": None, "op": "other", "what": "plus one"}, {"line": w.get("line"), "op": "insert", "table": T}])
                lock = " under FOR UPDATE on the last row" if h["lock"] else ""
                out.append(make("next_number", text=f"{read_sql}|{col}|{file}:{i + 1}",
                                why=f"{h['name']} ({h['file']}:{h['line']}) reads the highest {T}.{col}{lock} and returns it plus one"
                                    + ("; a unique key on it" if key else "; no unique key on it"), **base))
    return out


def _trigger_candidates(idx, inventory: dict, catalog: dict | None, make, counts: dict) -> list[dict]:
    from .rules import bare
    fns: dict[str, tuple] = {}
    triggers: dict[str, list[dict]] = {}
    for q in sorted(idx.sites, key=lambda q: (q.get("file") or "", q.get("line") or 0)):
        sql = q.get("sql") or ""
        for m in FUNC.finditer(sql):
            fns[bare(m.group(1))] = (q, m)              # the last definition (migrations run in file order) wins
        for m in TRIGGER.finditer(sql):
            triggers.setdefault(bare(m.group(2)), []).append({"table": bare(m.group(1)), "sql": m.group(0), "site": q})
    out = []
    for name, (q, m) in fns.items():
        body = m.group(3)
        rd = TRIGGER_READ.search(body)
        if not rd or not PLUS_ONE.search(body):
            continue
        var, T = rd.group(2), bare(rd.group(3))
        nm = re.search(rf"\bNEW\.\"?(\w+)\"?\s*:?=\s*([^;]*\b{re.escape(var)}\b[^;]*);", body, re.I)
        trig = next((t for t in triggers.get(name, []) if t["table"] == T), None)
        if not nm or not trig:
            continue
        if GUARD.search(body) or re.search(r"\bFOR\s+(?:NO\s+KEY\s+)?UPDATE\b", body, re.I):
            counts["already_safe.next_number_locked"] = counts.get("already_safe.next_number_locked", 0) + 1
            continue
        C, new_expr = nm.group(1), nm.group(2).strip()
        d = definition(T, inventory, catalog, "postgres") or {}
        col = next((c for c in d.get("columns") or [] if c["name"].lower() == C.lower()), None)
        if col is None or col["family"] not in ("int", "text"):
            continue
        key = next((sorted(u) for u in unique_sets(T, inventory, catalog, d.get("create_sql") or "") if C.lower() in u), None)
        if key is None and not NUMBERISH.search(C):
            continue
        sel = rd.group(1)
        text_order = bool(re.search(rf"\bmax\s*\(\s*\"?{re.escape(C)}\"?\s*\)", sel, re.I)) and col["family"] == "text"
        pads = [a for _, _, a in _lpads(new_expr) if len(a) >= 2 and a[1].isdigit()]
        width = int(pads[0][1]) if pads else 0
        line = int(q.get("line") or 1) + (q.get("sql") or "")[:m.start()].count("\n")
        base = dict(file=q["file"], line=line, symbol=name, engine="postgres", site=None, form="trigger", column=C, family=col["family"],
                    width=width, unique=key or [], write="insert", in_tx=False, tables=[T], origin_site=q.get("id"), runs_on_insert=True,
                    function_sql=m.group(0), trigger_sql=trig["sql"], var=var, new_expr=new_expr,
                    steps=[{"line": line, "op": "select", "table": T, "sql": rd.group(0)[:400]}, {"line": None, "op": "other", "what": "plus one"},
                           {"line": int(trig["site"].get("line") or 0), "op": "insert", "table": T}])
        out.append(make("next_number", text=f"trigger:{name}|{C}", why=f"a BEFORE INSERT trigger ({name}) reads the highest {T}.{C} and sets "
                        "the new row's number to it plus one" + ("; a unique key on it" if key else "; no unique key on it"), **base))
        if pads or text_order:
            kind = "pad_width" if pads else "text_order"
            w1 = max(width, 1)
            how = f"at its {10 ** w1:,}th number (lpad to {w1} digits)" if kind == "pad_width" else f"past …{'9' * w1} (text order)"
            why = (f"lpad(.., {w1}) cuts the {10 ** w1:,}th number to an earlier one, so every later create fails" if kind == "pad_width" else
                   f"reads the highest {T}.{C} in text order: every create after the last {w1}-digit number computes the same number")
            out.append(make("next_number_cliff", text=f"trigger:{name}|{C}|{kind}", how=how, why=why, cliff={"kind": kind, "width": w1}, **base))
    return out


# --- the scenario's facts (plan.py) -------------------------------------------------------------------------------------

def facts(cand: dict, inventory: dict, catalog: dict | None, engine: str, settings: dict) -> dict:
    from .bind import create_statements
    if engine != "postgres":
        raise Unbound("modelled on PostgreSQL only")
    T, C = cand["tables"][0], cand["column"]
    d = definition(T, inventory, catalog, engine)
    if not d:
        raise Unbound(f"no definition of {T} in the repository or the catalog")
    T = d["name"]
    cols = {c["name"].lower(): c for c in d["columns"]}
    num = cols.get(C.lower())
    if num is None:
        raise Unbound(f"{T}.{C} is not in its definition")
    C = num["name"]
    setup = create_statements(d, engine)
    key = [k for k in cand.get("unique") or []]
    if key and not any(set(key) == u for u in unique_sets(T, {}, None, "\n".join(setup))):
        setup.append(f"CREATE UNIQUE INDEX codecop_unique_number ON {quote(T)} ({', '.join(quote(cols[k]['name']) for k in key if k in cols)})")
    fixed: dict[str, object] = {}            # column -> value every created row carries (the read's own conditions)
    read_sql, read_params, wrap = "", {}, ""
    if cand.get("form") == "code":
        rsql = _pg(named(values_named(cand.get("read_sql") or "", {}))[0])
        a = analyze(rsql, engine)
        for f in a["filters"]:
            if f["table"].lower() == T.lower() and f["op"] == "eq":
                fixed[f["column"].lower()] = f["value"]
        for n, p in a["params"].items():
            ctx = re.escape(f":{n}")
            if re.search(rf"\bI?LIKE\s+{ctx}\s*\|\|\s*'%'", rsql, re.I):
                read_params[n] = PREFIX
            elif re.search(rf"\bI?LIKE\s+{ctx}", rsql, re.I):
                read_params[n] = PREFIX + "%"
            elif re.search(rf"~\*?\s*{ctx}|SIMILAR\s+TO\s+{ctx}", rsql, re.I):
                read_params[n] = "^" + re.escape(PREFIX)
            elif re.search(rf"\bSUBSTR(?:ING)?\s*\([^;]*?(?:,|\bFROM)\s*{ctx}", rsql, re.I):
                # typed: a driver's int8 makes substring(text, ..) the regular-expression form
                read_params[n] = len(PREFIX) + 1
                rsql = re.sub(rf"{ctx}\b", f"CAST(:{n} AS int)", rsql)
            elif p.get("op") == "eq" and p.get("column") and (p.get("table") or "").lower() == T.lower():
                fam = (cols.get(p["column"].lower()) or {}).get("family", "text")
                read_params[n] = fixed[p["column"].lower()] = {"int": 7, "uuid": "00000000-0000-0000-0000-0000000000c7"}.get(fam, "c7")
            else:
                raise Unbound(f"placeholder :{n} of the read is not one the scenario can bind")
        wrap = rsql if last_read(cand.get("read_sql") or "")["form"] == "max" else f'SELECT {quote(C)} FROM ({rsql}) codecop_last'
        read_sql = rsql
    key_low = {k.lower() for k in key}
    fresh = {}
    pk = [c for c in d["columns"] if c.get("pk")]
    for u in unique_sets(T, {}, None, "\n".join(setup)) + [{c["name"].lower() for c in pk}]:
        if C.lower() in u:
            continue
        for k in u:
            if k in cols and k not in fixed and not (cols[k].get("default") and cols[k].get("pk")):
                fresh[k] = cols[k]["family"]
    for k in key_low - {C.lower()}:
        fixed.setdefault(k, {"int": 7, "uuid": "00000000-0000-0000-0000-0000000000c7"}.get(cols[k]["family"], "c7") if k in cols else "c7")
    for k, fam in fresh.items():
        if fam not in ("int", "uuid", "text"):
            raise Unbound(f"{T}.{k} is unique and not a number, a uuid or text")
    names, vals, frees = [], [], {}
    for c in d["columns"]:
        low = c["name"].lower()
        if c.get("generated") or low == C.lower():
            continue
        if low in fixed:
            names.append(c["name"])
            vals.append(literal(fixed[low], c["family"], engine))
        elif low in fresh:
            names.append(c["name"])
            vals.append(f":codecop_f{len(frees)}")
            frees[f"codecop_f{len(frees)}"] = c["family"]
        elif c["not_null"] and not c["default"]:
            names.append(c["name"])
            vals.append(default_value(c["family"], engine))
    with_num = cand.get("form") == "code"
    cl = ", ".join(quote(n) for n in names + ([C] if with_num else []))
    vl = ", ".join(vals + ([":codecop_num"] if with_num else []))
    insert_sql = f"INSERT INTO {quote(T)} ({cl}) VALUES ({vl})" if cl else f"INSERT INTO {quote(T)} DEFAULT VALUES"
    write_sql, rows_needed = insert_sql, 0
    if cand.get("write") == "update" and cand.get("form") == "code":
        if num["not_null"]:
            raise Unbound(f"{T}.{C} is NOT NULL: rows waiting for a number cannot be seeded")
        if len(pk) != 1 or pk[0]["family"] not in ("int", "uuid", "text"):
            raise Unbound(f"{T} has no one-column key of a number, a uuid or text")
        pkx = unique_expr(pk[0]["family"], engine, "s")
        write_sql = (f"UPDATE {quote(T)} SET {quote(C)} = :codecop_num WHERE {quote(pk[0]['name'])} = "
                     f"(SELECT {pkx} FROM (SELECT CAST(:codecop_row AS int) AS x) codecop_r)")
        rows_needed = 1
    out = {"_extracted": True, "table": T, "column": C, "family": num["family"], "form": cand.get("form"), "width": int(cand.get("width") or 0),
           "prefix": PREFIX if num["family"] == "text" and cand.get("form") == "code" else "", "setup": setup, "read_sql": wrap,
           "read_params": read_params, "write_sql": write_sql, "write": cand.get("write") or "insert", "fresh": frees,
           "in_tx": bool(cand.get("in_tx")), "gap_ms": settings.get("check_gap_ms"), "seed_update_rows": rows_needed,
           "seed_sql": _seed(d, C, fixed, fresh, engine), "read_text": cand.get("read_sql") or "", "cliff": cand.get("cliff"),
           "cliff_creates": int(settings.get("cliff_creates") or 3), "cliff_rows": int(settings.get("cliff_rows") or 1_000_000),
           "unique": key, "scope": sorted(k for k in fixed if k != C.lower() and (k in key_low or k in {
               (p.get("column") or "").lower() for p in (analyze(read_sql, engine)["params"].values() if read_sql else [])}))}
    if cand.get("form") == "trigger":
        fn = cand["function_sql"]
        rd = TRIGGER_READ.search(fn)
        if not rd:
            raise Unbound("the trigger's read was not found again")
        var = cand["var"]
        widened = _widen(fn)
        out.update(function_sql=fn, trigger_sql=cand["trigger_sql"],
                   function_sequence=_widen(fn[:rd.start()] + f"{var} := nextval('{SEQ}');" + fn[rd.end():]),
                   function_counter=_widen(fn[:rd.start()] + f"UPDATE {COUNTER} SET n = n + 1 WHERE k = 1 RETURNING n INTO {var};" + fn[rd.end():]),
                   function_widened=widened, new_expr=_inline(cand["new_expr"], fn, var), read_text=rd.group(0))
    return out


def _widen(fn: str) -> str:
    """lpad(a, w, p) -> lpad(a, greatest(w, length(a)), p): a number longer than w digits is kept whole."""
    for a, b, args in reversed(_lpads(fn)):
        if len(args) >= 2 and args[1].isdigit():
            fn = fn[:a] + f"LPAD({args[0]}, greatest({args[1]}, length({args[0]}))" + "".join(f", {x}" for x in args[2:]) + ")" + fn[b:]
    return fn


def _inline(expr: str, fn: str, var: str) -> str:
    """The trigger's NEW.col expression with its local variables replaced by what they were set to, and the number by x."""
    assigns = {m.group(1).lower(): m.group(2).strip() for m in re.finditer(r"(?<![\w.])(\w+)\s*:=\s*([^;]+);", fn) if m.group(1).lower() != var.lower()}
    for _ in range(3):
        expr = re.sub(r"(?<![\w.'])(\w+)(?![\w(])", lambda m: f"({assigns[m.group(1).lower()]})" if m.group(1).lower() in assigns else m.group(0), expr)
    return re.sub(rf"(?<![\w.]){re.escape(var)}\b", "x", expr)


def _seed(d: dict, C: str, fixed: dict, fresh: dict, engine: str) -> dict:
    """{cols, vals}: the other columns of a seeded row (fresh ones per row from the series column x)."""
    cols, vals = [], []
    for c in d["columns"]:
        low = c["name"].lower()
        if c.get("generated") or low == C.lower():
            continue
        if low in fixed:
            cols.append(c["name"])
            vals.append(literal(fixed[low], c["family"], engine))
        elif low in fresh or c.get("pk") and not c.get("default"):
            cols.append(c["name"])
            vals.append(unique_expr(c["family"], engine, "s"))
        elif c["not_null"] and not c["default"]:
            cols.append(c["name"])
            vals.append(default_value(c["family"], engine))
    return {"cols": cols, "vals": vals}


# --- the scenario (scenarios.py) ------------------------------------------------------------------------------------------

def _number(f: dict, n: int):
    if f["family"] == "int":
        return int(n)
    return f["prefix"] + (str(n).zfill(f["width"]) if f["width"] else str(n))


def _last(rows) -> int:
    v = rows[0][0] if rows and rows[0] else None
    if v is None:
        return 0
    if isinstance(v, int):
        return v
    m = re.search(r"(\d+)\D*$", str(v))
    return int(m.group(1)) if m else 0


def _seed_rows(f: dict, number_sql: str, n: int, start: int = 1) -> str:
    s = f["seed_sql"]
    cols = ", ".join(quote(c) for c in s["cols"] + [f["column"]])
    vals = ", ".join(s["vals"] + [number_sql])
    return f"INSERT INTO {quote(f['table'])} ({cols}) SELECT {vals} FROM generate_series({int(start)}, {int(start) + int(n) - 1}) AS g(x)"


def _modelled(f: dict, cliff: bool = False) -> dict:
    t = f.get("table") or "codecop_items"
    if cliff:               # a text number read in text order, padded to 3 digits
        return {**f, "table": t, "column": "n", "family": "text", "form": "code", "width": 3, "prefix": PREFIX, "read_params": {}, "fresh": {},
                "setup": [f"CREATE TABLE {quote(t)} (id bigserial PRIMARY KEY, n text UNIQUE)"], "write": "insert", "in_tx": False,
                "read_sql": f"SELECT n FROM {quote(t)} ORDER BY n DESC LIMIT 1", "write_sql": f"INSERT INTO {quote(t)} (n) VALUES (:codecop_num)",
                "seed_update_rows": 0, "seed_sql": {"cols": [], "vals": []}, "read_text": f"SELECT n FROM {t} ORDER BY n DESC LIMIT 1",
                "unique": ["n"], "cliff": {"kind": "text_order", "width": 3}}
    return {**f, "table": t, "column": "n", "family": "int", "form": "code", "width": 0, "prefix": "", "read_params": {}, "fresh": {},
            "setup": [f"CREATE TABLE {quote(t)} (id bigserial PRIMARY KEY, n int UNIQUE)"], "read_sql": f"SELECT max(n) FROM {quote(t)}",
            "write_sql": f"INSERT INTO {quote(t)} (n) VALUES (:codecop_num)", "write": "insert", "in_tx": False, "seed_update_rows": 0,
            "seed_sql": {"cols": [], "vals": []}, "read_text": f"SELECT max(n) FROM {t}", "unique": ["n"]}


def build_scenario(f: dict, cliff: bool = False):
    from .scenarios import Scenario
    if not f.get("setup"):
        f = _modelled(f, cliff)
    gap = float(f.get("gap_ms") if f.get("gap_ms") is not None else 1)
    sessions, ops = (1, int(f.get("cliff_creates") or 3)) if cliff else (int(f.get("sessions") or 8), int(f.get("operations") or 20))
    T, C = f["table"], f["column"]
    trigger = f.get("form") == "trigger"
    kind = (f.get("cliff") or {}).get("kind") if cliff else None
    w = int((f.get("cliff") or {}).get("width") or f.get("width") or 1)
    top = 10 ** w - 1 if cliff else 0                     # the highest number seeded: the last one before the cliff
    if cliff and (top if kind == "pad_width" else 1) > int(f.get("cliff_rows") or 1_000_000):
        raise Unbound(f"the cliff needs {top:,} rows seeded, more than cliff_rows ({f.get('cliff_rows')})")
    if cliff and not kind:
        raise Unbound("no cliff to seed")
    fresh_n = itertools.count(1)

    def seeding() -> list[str]:
        if not cliff:
            return []
        if trigger:
            expr = f.get("new_expr") or "x"
            return [_seed_rows(f, expr, top) if kind == "pad_width" else _seed_rows(f, expr, 1, start=top)]
        lit = literal(_number(f, top), f["family"], "postgres")
        return [_seed_rows(f, lit, 1)]

    def program(mode: str) -> Program:
        start = top + 1
        setup = list(f["setup"]) + seeding()
        if f.get("seed_update_rows"):
            setup.append(_seed_rows(f, "NULL", sessions * ops + 1, start=UPDATE_ROWS))
        if mode == "sequence":
            setup.append(f"CREATE SEQUENCE {SEQ} START WITH {start}")
        if mode == "counter":
            setup += [f"CREATE TABLE {COUNTER} (k int PRIMARY KEY, n bigint NOT NULL)", f"INSERT INTO {COUNTER} VALUES (1, {start - 1})"]
        if trigger:
            setup += [{"none": f["function_sql"], "sequence": f.get("function_sequence"), "counter": f.get("function_counter")}[mode], f["trigger_sql"]]

        def step(s, i, k):
            if f.get("in_tx"):
                s.begin()
            p = {n: _fresh_value(fam, fresh_n) for n, fam in (f.get("fresh") or {}).items()}
            if not trigger:
                if mode == "none":
                    n = _last(s.q(f["read_sql"], f.get("read_params") or {})) + 1
                elif mode == "sequence":
                    n = int(s.q(f"SELECT nextval('{SEQ}')")[0][0])
                else:
                    n = int(s.q(f"UPDATE {COUNTER} SET n = n + 1 WHERE k = 1 RETURNING n")[0][0])
                p["codecop_num"] = _number(f, n)
                if f.get("seed_update_rows"):
                    p["codecop_row"] = UPDATE_ROWS + i * ops + k + 1
                if gap:
                    s.call(gap)
            s.q(f["write_sql"], p)
            if f.get("in_tx"):
                s.commit()
            return True

        def check(c, sessions_):
            row = c.run(f"SELECT coalesce(sum(n - 1), 0), coalesce(sum(n), 0) FROM (SELECT count(*) AS n FROM {quote(T)} "
                        f"WHERE {quote(C)} IS NOT NULL GROUP BY {quote(C)}) s")[0]
            dups = int(row[0] or 0)
            return {"duplicates": dups, "rows": int(row[1] or 0)}, dups, dups == 0
        return Program(setup=setup, step=step, check=check)

    variants = {"before": program("none"), "after": program("sequence")}
    if not cliff:
        variants["after_lock"] = program("counter")
    read_text = f.get("read_text") or f.get("read_sql") or ""
    before = (f"-- trigger: {read_text.strip()}" if trigger else f"{read_text}\n-- the number: the last one + 1") + f"\n-- then: insert into {T} ({C})"
    seq = f"{T.split('.')[-1]}_{C}_seq"
    after = (f"-- either: a sequence, started past the highest number today\nCREATE SEQUENCE {seq} START WITH <highest {C} + 1>;\n"
             f"-- the number: nextval('{seq}')" + (" in place of the read" if not trigger else f" in place of the trigger's read") +
             ("\n-- and lpad(n::text, greatest(w, length(n::text)), '0'): a longer number is kept whole" if kind == "pad_width" else "") +
             ("" if cliff else f"\n-- or: a counter row, raised and read in one statement (gapless; creates wait for each other until commit)\n"
                               f"UPDATE <counters> SET n = n + 1 WHERE name = '{T}.{C}' RETURNING n;"))
    total = sessions * ops
    return Scenario("next_number_cliff" if cliff else "next_number", "postgres", variants,
                    invariant="every create gets a number of its own", statements="extracted" if f.get("_extracted") else "modelled",
                    sessions=sessions, operations=ops, think_ms=gap, of=total,
                    fix={"change": "sequence_or_counter", "before": before, "after": after},
                    tradeoff="A sequence leaves gaps when a create rolls back (unique and increasing, not gapless); a counter row is "
                             "gapless but makes creates wait for each other until commit.",
                    compared="creates that failed or share a number")
