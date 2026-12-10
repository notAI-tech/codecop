"""check_then_insert: a handler reads "is there a row for this key?" and inserts one when there is none, with nothing
that makes the key unique (no unique index or primary key on the key's columns, no lock, not serializable, not an
upsert). Two requests at once both read nothing and both insert.

The rule (free): in one function, a keyed SELECT of a table with no lock, then an INSERT into the same table that
writes every column the read compares with a value, the code testing the read's result between them (`if (!found)`,
`if x is None`, an `exists()` in the condition); not when a unique index or the primary key covers those columns, the
block is serializable or repeatable read, a lock (FOR UPDATE, an advisory lock, LOCK TABLE) is taken in the function
before the insert, or the insert is an upsert.

The scenario (PostgreSQL): each session, per operation, picks one of `hot_rows` fresh keys of that round and runs the
repository's read; when it finds nothing, it pauses `check_gap_ms` (the round trip to the insert) and runs the
repository's insert. Invariant: at most one row per key that the read's own conditions select. Two fixes, both
measured, neither chosen for the code: a unique index on the key (partial, on the read's conditions) with the insert
made `ON CONFLICT DO NOTHING` (a schema decision), and a lock on the key taken before the read (an advisory lock in
one transaction).
"""

from __future__ import annotations

import itertools
import re
import uuid

from sqlglot import exp

from .bind import Unbound, analyze, named, parse, quote
from .schedule import Program

UPSERT = re.compile(r"\bON\s+CONFLICT\b|\bON\s+DUPLICATE\s+KEY\b|\bINSERT\s+OR\s+(?:IGNORE|REPLACE)\b|^\s*(?:REPLACE|MERGE)\b|\bWHERE\s+NOT\s+EXISTS\b", re.I)
UPSERT_OPS = {"upsert", "get_or_create", "update_or_create", "createmany", "bulk_create", "insert_ignore", "on_conflict_do_nothing"}
# skipped whatever the keys: many rows at once, or a re-check inside the insert itself
NOT_ONE_ROW = re.compile(r"\bWHERE\s+NOT\s+EXISTS\b", re.I)
BULK_OPS = {"createmany", "bulk_create"}
# an upsert names the key it conflicts on: the database refuses it unless a unique index covers those columns
CONFLICT_TARGET = re.compile(r"\bON\s+CONFLICT\s*\(([^)]*)\)", re.I)
# an ORM upsert whose key must be a unique field (Prisma's `where` is a WhereUniqueInput)
UNIQUE_BY_API = {"upsert"}
# a value the code writes as "this or nothing"
NULLABLE_VALUE = re.compile(r"(?:\?\?|\|\|)\s*(?:null|undefined)\s*$|\bor\s+None\s*$|\bif\b.*\belse\s+None\s*$")
LOCKING = re.compile(r"\bpg_(?:try_)?advisory(?:_xact)?_lock\b|\bLOCK\s+TABLE\b|\bFOR\s+(?:NO\s+KEY\s+)?UPDATE\b|\bFOR\s+(?:KEY\s+)?SHARE\b|"
                     r"\bGET_LOCK\s*\(", re.I)
# a read that picks one row by an order (ORDER BY .. LIMIT 1), and the ORDER BY of Rails' `.first` / `.take` on the key
ORDERED_PICK = re.compile(r"\bORDER\s+BY\b[^;]*\bLIMIT\s+1\b", re.I | re.S)
PK_FIRST = re.compile(r"\bORDER\s+BY\s+(?:\"?\w+\"?\.)?\"?id\"?(?:\s+ASC)?\s+LIMIT\b", re.I)
# a row lock an ORM takes in code (Rails `with_lock` / `lock!` on the parent record): callers for that row run one at a time
ORM_LOCK = re.compile(r"(?<![\w.])with_lock\b|\.with_lock\b|\block!|\.lock\.(?:find|first|take|where)\b", re.I)
# the source between the read and the insert tests the read's result
NOT_FOUND = re.compile(r"ErrNoRows|NoResultFound|DoesNotExist|RowNotFound|NotFound|rowCount\s*===?\s*0|\.length\s*===?\s*0|is\s+None\b|==\s*nil\b|"
                       r"\bif\s*\(?\s*!|\bif\s+not\b|\bunless\b", re.I)
ASSIGN = [re.compile(p) for p in (r"(?:const|let|var)\s+(?:\{[^}]*\}|\[([A-Za-z_$][\w$]*)[^\]]*\]|([A-Za-z_$][\w$]*))\s*(?::[^=]+)?=",
                                  r"^\s*([A-Za-z_]\w*)\s*(?:,\s*\w+\s*)?:?=(?!=)", r"^\s*(?:let\s+(?:mut\s+)?)?([A-Za-z_]\w*)\s*(?::[^=]+)?=(?!=)")]
GUILLEMET = re.compile(r"«([^»]*)»")
CAUGHT = re.compile(r"IntegrityError|UniqueViolation|unique_violation|UniqueConstraint(?:Error|Violation)|DuplicateKey|P2002|23505|"
                    r"ER_DUP_ENTRY|SQLITE_CONSTRAINT_UNIQUE|isUniqueViolation", re.I)
DEFINITION = re.compile(r"(?:def|async\s+def|func|fn|pub\s+(?:async\s+)?fn|function|async\s+function|export\s|public\s|private\s|protected\s|static\s|class\s|@)|"
                        r"(?!(?:if|for|while|switch|catch|else|with|try)\b)(?:async\s+)?\w+\s*\([^)]*\)\s*(?::\s*[^{]+)?\{\s*$")
AGGREGATE = re.compile(r"^\s*SELECT\s+(?:DISTINCT\s+)?(?:count|sum|avg|min|max)\s*\(", re.I)


def values_named(sql: str, names: dict[str, str]) -> str:
    """The ORM's «value» parts as :names, the same text the same name across statements (`names` is shared); an
    «optional: ...» filter the ORM adds at run time is left out (TRUE)."""
    def repl(m: re.Match) -> str:
        text = m.group(1).strip()
        if text.lower().startswith("optional"):
            return "TRUE"
        if text not in names:
            names[text] = f"codecop_v{len(names) + 1}"
        return f":{names[text]}"
    return GUILLEMET.sub(repl, sql or "")


def _idents(text: str) -> set[str]:
    return {w.lower() for w in re.findall(r"[A-Za-z_]\w*", text or "") if w.lower() not in ("null", "none", "nil", "true", "false", "pk")}


def _eq_params(a: dict, main: str) -> dict[str, str]:
    """{placeholder: column} of the read's equality filters on its main table."""
    return {n: p["column"] for n, p in a["params"].items()
            if p.get("op") == "eq" and p.get("column") and (p.get("table") or "").lower() == main.lower()}


def _slot(value: str) -> str:
    """The placeholder's name of a VALUES text (`:name` or `%(name)s`), '' for any other value."""
    m = re.fullmatch(r"\s*(?::(\w+)|%\((\w+)\)s)\s*", value or "")
    return (m.group(1) or m.group(2)) if m else ""


def row_satisfies(pred: str, row: dict[str, str] | None) -> bool:
    """The inserted row (column -> VALUES text; a column left out is NULL) meets a partial index's predicate, by
    conjuncts the row's literals decide: `col IS NULL`, `col IS NOT NULL`, `col = 'x'`, `col`, `NOT col`. Anything
    else, or no row known, is not met: the key is then not taken to guard the insert."""
    if row is None:
        return False
    for part in re.split(r"\s+AND\s+", re.sub(r"^\(+|\)+$", "", pred.strip()), flags=re.I):
        m = re.fullmatch(r'\(*\s*(NOT\s+)?"?(\w+)"?\s*(IS\s+NOT\s+NULL|IS\s+NULL|=\s*(.+?))?\s*\)*', part.strip(), re.I)
        if not m:
            return False
        neg, col, op, lit = m.group(1), m.group(2).lower(), (m.group(3) or "").upper(), m.group(4)
        val = (row.get(col) or "NULL").strip()
        known = not _slot(val) and not re.search(r"[«$?]", val)
        if op.startswith("IS NOT"):
            if not known or val.upper() == "NULL":
                return False
        elif op.startswith("IS"):
            if val.upper() != "NULL":
                return False
        elif lit is not None:
            if neg or not known or val.lower().strip("'") != lit.strip().lower().strip("'"):
                return False
        elif not known or val.upper() != ("FALSE" if neg else "TRUE"):
            return False
    return True


def unique_sets(table: str, inventory: dict, catalog: dict | None, create_sql: str = "",
                row: dict[str, str] | None = None) -> list[set[str]]:
    """Column sets a unique index or the primary key makes unique (lowercased): inventory, catalog, the definition. A
    partial unique index counts only when the inserted `row` meets its predicate (row_satisfies)."""
    bare = table.split(".")[-1].lower()
    out: list[set[str]] = []
    for t in (inventory or {}).get("tables") or []:
        if str(t.get("name") or "").split(".")[-1].lower() != bare:
            continue
        if t.get("primary_key"):
            out.append({c.strip().strip('"').lower() for c in str(t["primary_key"]).split(",") if c.strip()})
        for i in t.get("indexes") or []:
            if i.get("unique") and i.get("columns") and (not (i.get("where") or i.get("partial"))
                                                         or row_satisfies(i.get("where") or "", row if i.get("where") else None)):
                out.append({str(c).lower() for c in i["columns"]})
    for conn in ((catalog or {}).get("connections") or {}).values():
        for t in conn.get("tables") or []:
            if str(t.get("name") or "").split(".")[-1].lower() != bare:
                continue
            for i in t.get("indexes") or []:
                d = i.get("definition") or ""
                m = re.search(r"\(([^)]*)\)", d)
                w = re.search(r"\)\s*WHERE\s+(.+)$", d, re.I | re.S)
                if m and re.search(r"\bUNIQUE\b", d, re.I) and (w is None or row_satisfies(w.group(1), row)):
                    out.append({c.strip().strip('"').lower() for c in m.group(1).split(",")})
            for c in t.get("constraints") or []:
                m = re.search(r"(?:PRIMARY\s+KEY|UNIQUE)\s*\(([^)]*)\)", c.get("definition") or "", re.I)
                if m and c.get("type") in ("p", "u"):
                    out.append({x.strip().strip('"').lower() for x in m.group(1).split(",")})
    for m in re.finditer(r"CREATE\s+UNIQUE\s+INDEX\b[^(;]*\(([^)]*)\)(?:\s*WHERE\s+([^;]+))?|(?:PRIMARY\s+KEY|UNIQUE)\s*\(([^)]*)\)",
                         create_sql or "", re.I):
        if m.group(2) and not row_satisfies(m.group(2), row):
            continue
        out.append({c.strip().strip('"').lower() for c in (m.group(1) or m.group(3)).split(",") if c.strip()})
    for line in (create_sql or "").splitlines():
        m = re.match(r'\s*"?(\w+)"?\s+[^,]*\b(?:PRIMARY\s+KEY|UNIQUE)\b', line, re.I)
        if m and not re.match(r"\s*(?:CONSTRAINT|PRIMARY|UNIQUE)\b", line, re.I):
            out.append({m.group(1).lower()})
    return [s for s in out if s]


def _known(table: str, inventory: dict, catalog: dict | None) -> bool:
    bare = table.split(".")[-1].lower()
    if any(str(t.get("name") or "").split(".")[-1].lower() == bare for t in (inventory or {}).get("tables") or []):
        return True
    return any(str(t.get("name") or "").split(".")[-1].lower() == bare
               for conn in ((catalog or {}).get("connections") or {}).values() for t in conn.get("tables") or [])


def _var_of(line: str) -> str:
    for p in ASSIGN:
        m = p.search(line or "")
        if m:
            got = next((g for g in m.groups() if g), "")
            if got and got not in ("await", "return", "if"):
                return got
    return ""


def tests_result(lines: list[str], read_line: int, insert_line: int) -> bool:
    """Whether the code between the read and the insert tests what the read found (the insert runs when it found none)."""
    first = lines[read_line - 1] if 0 < read_line <= len(lines) else ""
    if re.search(r"\b(?:if|unless|elif)\b", first):
        return True                                         # `if not X.objects.filter(..).exists():`, `if (await db.x.findFirst(..))`
    var = _var_of(first) or (_var_of(lines[read_line - 2]) if read_line >= 2 else "")
    between = lines[read_line:max(read_line, insert_line - 1)]
    for ln in between:
        if var and re.search(rf"\b(?:if|unless|elif|else\s+if)\b[^\n]*\b{re.escape(var)}\b|\b{re.escape(var)}\b\s*(?:\?\?|\|\|)", ln):
            return True
        if NOT_FOUND.search(ln) and re.search(r"ErrNoRows|NoResultFound|DoesNotExist|RowNotFound|NotFound", ln):
            return True
    return False


def candidates(idx, inventory: dict, blocks: list[dict], root, catalog: dict | None, make, counts: dict) -> list[dict]:
    """Rule candidates (`idx` is rules.Index, `make` rules.candidate)."""
    from .rules import bare, lock_of, step_of
    out: list[dict] = []
    in_block: dict[tuple[str, int], dict] = {}
    for b in blocks:
        for st in b.get("steps") or []:
            if not st.get("via"):
                in_block[(b["file"], st["line"])] = b
    texts: dict[str, list[str]] = {}
    for file, qs in idx.by_file.items():
        by_fn: dict[str, list[dict]] = {}
        for q in qs:
            if q.get("symbol"):
                by_fn.setdefault(q["symbol"], []).append(q)
        for fn, group in by_fn.items():
            inserts = [w for w in group if (w.get("statement") or "") == "insert"]
            if not inserts:
                continue
            for r in group:
                if (r.get("statement") or "") != "select" or lock_of(r.get("sql") or "") or (r.get("engine") or "") not in ("postgres", ""):
                    continue
                t = bare((r.get("tables") or [""])[0])
                for w in inserts:
                    if (w.get("line") or 0) <= (r.get("line") or 0) or bare((w.get("writes") or w.get("tables") or [""])[0]) != t:
                        continue
                    got = _pair(r, w, group, in_block, inventory, catalog, root, texts, counts)
                    if got is None:
                        continue
                    out.append(make("check_then_insert", file=file, line=r["line"], symbol=fn, text=f"{r.get('sql')}|{w.get('sql')}",
                                    engine=r.get("engine") or "postgres",
                                    why=f"reads {t} by {', '.join(got)} and inserts one when it finds none; nothing makes "
                                        f"({', '.join(got)}) unique", site=None,
                                    read_sql=r.get("sql"), insert_sql=w.get("sql"), insert_line=w.get("line"), key_columns=got,
                                    tables=[t], origin_site=r.get("id"),
                                    steps=[step_of(r), {"line": None, "op": "other", "what": "none found"}, step_of(w)]))
                    break
    return out


def _pair(r: dict, w: dict, group: list[dict], in_block: dict, inventory: dict, catalog: dict | None, root, texts: dict,
          counts: dict) -> list[str] | None:
    """The key columns when the read and the insert are a check-then-insert with nothing that makes the key unique."""
    op = str((w.get("orm") or {}).get("operation") or "").lower()
    wtext = w.get("sql") or ""
    if NOT_ONE_ROW.search(wtext) or op in BULK_OPS or op in UNIQUE_BY_API and (w.get("orm") or {}).get("library") == "prisma":
        counts["already_safe.check_insert_upsert"] = counts.get("already_safe.check_insert_upsert", 0) + 1
        return None
    # an upsert (ON CONFLICT DO NOTHING, get_or_create, ...) is safe only when a unique key covers the checked columns:
    # with none, it never conflicts and inserts the duplicate like a plain insert
    upsert = bool(UPSERT.search(wtext)) or op in UPSERT_OPS
    if ORDERED_PICK.search(r.get("sql") or "") and not PK_FIRST.search(r.get("sql") or ""):
        # `post.comments.order(:created_at).last`, `ORDER BY created_at DESC LIMIT 1`: the latest (or earliest) of the rows sharing
        # the filter, read for its content. Many rows per filter is the design, so the filter is not a key the insert
        # keeps unique; an existence check reads by the key alone (Rails `.first` orders by the primary key: that one stays)
        counts["check_insert_ordered_read"] = counts.get("check_insert_ordered_read", 0) + 1
        return None
    if AGGREGATE.search(r.get("sql") or ""):
        # a count checked against a cap (`count >= 10`) is a different invariant from one row per key
        counts["check_insert_aggregate_read"] = counts.get("check_insert_aggregate_read", 0) + 1
        return None
    names: dict[str, str] = {}
    try:
        rsql, _ = named(values_named(r.get("sql") or "", names))
        wsql, _ = named(values_named(w.get("sql") or "", names))
        a, ins = analyze(rsql, "postgres"), analyze(wsql, "postgres")
    except Unbound:
        return None
    if not a["main"] or a["main"].lower().split(".")[-1] != (ins["main"] or "").lower().split(".")[-1]:
        return None
    t = a["main"].lower().split(".")[-1]
    if any((q.get("statement") or "") == "delete" and (r.get("line") or 0) < (q.get("line") or 0) < (w.get("line") or 0)
           and (str((q.get("writes") or q.get("tables") or [""])[0]).lower().split(".")[-1] == t
                or re.search(r"\bDELETE\s+FROM\s+[\w.\"]*«", q.get("sql") or "", re.I)) for q in group):
        # the rows read are deleted and written again (replace the set): the insert does not hang on finding none; a
        # delete of a table named at run time (`DELETE FROM «table»`) may be this one: not told, not claimed
        counts["check_insert_replaced"] = counts.get("check_insert_replaced", 0) + 1
        return None
    keys = _eq_params(a, a["main"])
    cols = {c.lower() for c in ins["insert_columns"]}
    kcols = sorted({c for c in keys.values()}, key=str.lower)
    if not kcols or not all(c.lower() in cols for c in kcols):
        return None
    # the same values: an ORM value text the read compares a key column with names something the insert writes there
    rev = {v: k for k, v in names.items()}
    vals = _insert_values(wsql, ins)
    for n, c in keys.items():
        rv, wv = rev.get(n), vals.get(c.lower())
        if rv is not None and wv is not None and wv.startswith(":") and rev.get(wv[1:]) is not None \
                and not _idents(rv) & _idents(rev[wv[1:]]):
            return None
    if not _known(a["main"], inventory, catalog):
        counts["check_insert_table_not_defined"] = counts.get("check_insert_table_not_defined", 0) + 1
        return None
    from .bind import definition
    d = definition(a["main"], inventory, catalog, "postgres") or {}
    low = {c.lower() for c in kcols}
    pk = {c["name"].lower() for c in d.get("columns") or [] if c.get("pk")}
    # the inserted row for a partial key's predicate: an ORM's «default» is the column left to its default
    row = {c: v for c, v in vals.items() if (rev.get(_slot(v)) or "").strip() != "default"} if vals else None
    # a unique key on the read's columns, or on some of them and other columns the insert writes (`(workspace_id,
    # name)` when the read filters on name and the insert writes both): the second insert of one request fails. For an
    # upsert, not when such another column may be NULL (`(program_id, external_id)`, external_id written as `x ??
    # null`, or a column the definition lets be NULL): NULLs never conflict, so ON CONFLICT DO NOTHING never fires
    uniques = unique_sets(a["main"], inventory, catalog, d.get("create_sql") or "", row)
    target = CONFLICT_TARGET.search(wtext)
    if upsert and target:
        uniques.append({c.strip().strip('"').lower() for c in target.group(1).split(",") if c.strip()})
    # the columns the read pins to values (`= ?`, `IN (?)`): a unique key within them conflicts on the row it looks for
    pinned = low | {p["column"].lower() for p in a["params"].values() if p.get("op") in ("eq", "in") and p.get("column")
                    and (p.get("table") or "").lower() == a["main"].lower()}
    # a filter the ORM reader left as text (`«Model.col == value»`: a column it could not resolve) still pins that column
    pinned |= {m.group(1).lower() for m in re.finditer(r"«\s*\w+\.(\w+)\s*==\s*[^»]*»", r.get("sql") or "")}
    def never_null(c: str) -> bool:
        """The insert writes the column a value that is not NULL (the definitions read from models seldom say NOT NULL:
        the value's own text decides)."""
        if not vals:
            return True                 # INSERT .. SELECT: its values are not read here
        v = vals.get(c)
        return v is not None and v.upper() != "NULL" and not NULLABLE_VALUE.search(rev.get(_slot(v), ""))
    if any(u <= pinned or u & low and u <= low | cols and not u & pk and (not upsert or all(never_null(c) for c in u - low))
           for u in uniques):
        k = "already_safe.check_insert_upsert" if upsert else "already_safe.check_insert_unique_key"
        counts[k] = counts.get(k, 0) + 1
        return None
    b = in_block.get((r["file"], r["line"])) or in_block.get((w["file"], w["line"]))
    if b and (b.get("isolation") or "").upper().startswith(("SERIALIZABLE", "REPEATABLE")):
        counts["already_safe.check_insert_serializable"] = counts.get("already_safe.check_insert_serializable", 0) + 1
        return None
    if any(LOCKING.search(q.get("sql") or "") and (q.get("line") or 0) <= (w.get("line") or 0) for q in group):
        counts["already_safe.check_insert_locked"] = counts.get("already_safe.check_insert_locked", 0) + 1
        return None
    if r["file"] not in texts:
        try:
            texts[r["file"]] = (root / r["file"]).read_text(errors="replace").splitlines()
        except (OSError, TypeError):
            texts[r["file"]] = []
    lines = texts[r["file"]]
    lo = int((b or {}).get("line") or r["line"])
    # from the enclosing function's start: a lock taken before the transaction block or the read counts too
    head = next((i + 1 for i in range(min(lo, len(lines)) - 1, -1, -1) if re.match(r"\s*(?:async\s+)?(?:def|func|function|fn)\b", lines[i])), lo)
    if any(ORM_LOCK.search(ln) for ln in lines[max(0, head - 1):int(w["line"])]):
        counts["already_safe.check_insert_locked"] = counts.get("already_safe.check_insert_locked", 0) + 1
        return None
    if any(LOCKING.search(ln) or re.search(r"advisory_?lock|\w*for_update\s*\(|\.lock\s*\(|withLock|acquire_?lock|(?<![\w.])_\w*lock\s*\(", ln, re.I)
           for ln in lines[max(0, lo - 1):int(w["line"])]):
        counts["already_safe.check_insert_locked"] = counts.get("already_safe.check_insert_locked", 0) + 1
        return None
    near = " ".join(lines[max(0, int(r["line"]) - 2):int(r["line"])])
    if re.search(r"new\s+(?:Set|Map)\s*\(|(?<![\w.])(?:set|frozenset|dict)\(\s*$|\.map\(\s*\(?\s*\w+\s*\)?\s*=>", near):
        # the rows read become a collection the code looks keys up in: not one row checked for absence by the read's key
        counts["check_insert_list_read"] = counts.get("check_insert_list_read", 0) + 1
        return None
    if not lines or not tests_result(lines, int(r["line"]), int(w["line"])):
        counts["check_insert_result_not_tested"] = counts.get("check_insert_result_not_tested", 0) + 1
        return None
    if any(CAUGHT.search(ln) for ln in _rest_of_function(lines, int(r["line"]), int(w["line"]))):
        # the code catches a unique violation of the insert: a unique key the inventory did not list stands behind it
        counts["already_safe.check_insert_catches_unique"] = counts.get("already_safe.check_insert_catches_unique", 0) + 1
        return None
    if upsert:
        counts["check_insert_upsert_without_unique_key"] = counts.get("check_insert_upsert_without_unique_key", 0) + 1
    return kcols


def _rest_of_function(lines: list[str], read_line: int, insert_line: int) -> list[str]:
    """The lines from the read to the end of its function: up to the next line indented less than the read that starts a
    definition."""
    depth = len(lines[read_line - 1]) - len(lines[read_line - 1].lstrip()) if 0 < read_line <= len(lines) else 0
    out = []
    for ln in lines[read_line - 1:]:
        ind = len(ln) - len(ln.lstrip())
        if len(out) > insert_line - read_line and ln.strip() and ind < depth and DEFINITION.match(ln.strip()):
            break
        out.append(ln)
    return out


def _insert_values(wsql: str, ins: dict) -> dict[str, str]:
    """{column (lowercased): its VALUES expression as text} of a one-row INSERT .. VALUES."""
    try:
        tree = parse(wsql, "postgres")
    except Unbound:
        return {}
    v = tree.args.get("expression")
    if not isinstance(v, exp.Values) or len(v.expressions) != 1:
        return {}
    row = v.expressions[0].expressions
    if len(row) != len(ins["insert_columns"]):
        return {}
    return {c.lower(): e.sql(dialect="postgres") for c, e in zip(ins["insert_columns"], row)}


# --- the scenario's facts (plan.py) -------------------------------------------------------------------------------------

def facts(cand: dict, inventory: dict, catalog: dict | None, engine: str, settings: dict) -> dict:
    from .plan import Seeder, _param_values
    if engine != "postgres":
        raise Unbound("modelled on PostgreSQL only")
    names: dict[str, str] = {}
    rsql, _ = named(values_named(cand.get("read_sql") or "", names))
    wsql, _ = named(values_named(cand.get("insert_sql") or "", names))
    r, w = analyze(rsql, engine), analyze(wsql, engine)
    rev = {v: k for k, v in names.items()}         # placeholder -> the ORM's «value» text
    T = r["main"]
    if not T or T.lower() != (w["main"] or "").lower():
        raise Unbound("the read and the insert are not on one table")
    seeder = Seeder(inventory, catalog, engine)
    defcols = {c["name"].lower(): c for c in seeder.d(T)["columns"]}
    keys = _eq_params(r, T)
    if not keys:
        raise Unbound("the read compares no column with a value")
    kfam = {}
    for c in set(keys.values()):
        fam = (defcols.get(c.lower()) or {}).get("family")
        if fam not in ("text", "uuid", "int"):
            raise Unbound(f"{T}.{c} is not text, a uuid or a number")
        kfam[c.lower()] = fam
    read_params = _param_values(r, seeder, set(keys), 1)
    # only whether the read finds a row matters: its column list (an ORM's field names, which may not be the column
    # names) is left out, its conditions kept
    rtree = parse(rsql, engine)
    if isinstance(rtree, exp.Select) and not rtree.args.get("group") and not rtree.args.get("distinct"):
        rsql = re.sub(r"%\((\w+)\)s", r":\1", rtree.select(exp.Literal.number(1), append=False).sql(dialect=engine))
    wsql = re.sub(r"\s+RETURNING\b.*$", "", wsql, flags=re.I | re.S)       # what the insert returns is not used either
    tree = parse(wsql, engine)
    v = tree.args.get("expression")
    if not isinstance(v, exp.Values) or len(v.expressions) != 1:
        raise Unbound("the insert is not one row of VALUES")
    row = v.expressions[0].expressions
    if len(row) != len(w["insert_columns"]):
        raise Unbound("VALUES does not match the column list")
    eq_lit = {f["column"].lower(): f["value"] for f in r["filters"] if f["table"].lower() == T.lower() and f["op"] == "eq"}
    nulls = {f["column"].lower() for f in r["filters"] if f["table"].lower() == T.lower() and f["op"] == "is_null"}
    ikeys, fresh, iparams = {}, {}, {}
    for col, e in zip(w["insert_columns"], row):
        low = col.lower()
        c = defcols.get(low)
        if c is None:
            raise Unbound(f"{T}.{col} is not in its definition")
        for ph in e.find_all(exp.Placeholder):
            n = str(ph.this)
            if low in kfam:
                ikeys[n] = next(k for k in keys.values() if k.lower() == low)
            elif low in eq_lit:
                iparams[n] = eq_lit[low] if c["family"] != "bool" else str(eq_lit[low]).lower() in ("true", "t", "1")
            elif low in nulls:
                iparams[n] = None
            elif c["pk"]:
                fresh[n] = c["family"]
            elif c["family"] == "time":
                iparams[n] = None if not c["not_null"] else "2026-01-01T00:00:00Z"
            elif c["family"] in ("json", "array", "bytes"):
                iparams[n] = None if not c["not_null"] else {"json": "{}", "array": "{}"}.get(c["family"], "x")
            elif not c["not_null"] and NULLABLE_VALUE.search(rev.get(n, "")):
                iparams[n] = None           # the code's own fallback (`x ?? null`): a constant here would collide on a unique key it is in
            else:
                iparams[n] = seeder.const(T, col)
    if not all(k.lower() in {c.lower() for c in ikeys.values()} for k in keys.values()):
        raise Unbound("the insert does not write every key column from a value")
    for n in w["params"]:
        if n not in ikeys and n not in fresh and n not in iparams:
            raise Unbound(f"placeholder :{n} of the insert is not bound")
    # a time the read compares and the insert leaves out (`sent_at >= «startOfToday»`) is the schema's default (now()),
    # which a definition read from the models may not carry
    written = {c.lower() for c in w["insert_columns"]}
    stamped = [f'ALTER TABLE {quote(T)} ALTER COLUMN "{col}" SET DEFAULT now()' for col in sorted(
        {p["column"] for p in r["params"].values() if (p.get("table") or "").lower() == T.lower() and p.get("column")
         and p["column"].lower() not in written and (defcols.get(p["column"].lower()) or {}).get("family") == "time"
         and not (defcols.get(p["column"].lower()) or {}).get("default")})]
    kcols = sorted({c for c in keys.values()}, key=str.lower)
    cond = _conditions(r, T)
    where = f" WHERE {cond}" if cond else ""
    klist = ", ".join(f'"{c}"' for c in kcols)
    dup_sql = (f"SELECT coalesce(sum(n - 1), 0), coalesce(sum(n), 0) FROM (SELECT count(*) AS n FROM {quote(T)}{where} "
               f"GROUP BY {klist}) s")
    unique_sql = f"CREATE UNIQUE INDEX codecop_one_per_key ON {quote(T)} ({klist}){where}"
    return {"_extracted": True, "table": T, "key_columns": kcols, "key_families": kfam, "read_sql": rsql, "read_params": read_params,
            "read_keys": keys, "insert_sql": wsql, "insert_keys": ikeys, "insert_params": iparams, "fresh": fresh,
            "setup": seeder.setup([T]) + stamped, "dup_sql": dup_sql, "unique_sql": unique_sql, "conditions": cond,
            "dropped_optional": "TRUE" in values_named(cand.get("read_sql") or "", {}),
            "read_text": cand.get("read_sql"), "insert_text": cand.get("insert_sql"),
            "key_texts": [next((f"«{x}»" for x, n in names.items() if n == p), f":{p}") for p in keys],
            "gap_ms": settings.get("check_gap_ms")}


def _conditions(a: dict, T: str) -> str:
    """The read's conditions with no value in them (`finished_at IS NULL`, `status = 'open'`), unqualified: what a row
    must satisfy to be found again."""
    tree = parse(a["sql"], "postgres")
    where = tree.args.get("where")
    if where is None:
        return ""
    parts = list(where.this.flatten()) if isinstance(where.this, exp.And) else [where.this]
    keep = []
    for p in parts:
        if p.find(exp.Placeholder) is not None or p.find(exp.Subquery, exp.Exists, exp.Select) is not None or isinstance(p, exp.Boolean):
            continue
        p = p.copy()
        for c in p.find_all(exp.Column):
            if c.table and a["aliases"].get(c.table, c.table).lower() not in (T.lower(), T.split(".")[-1].lower()):
                break
            c.set("table", None)
            c.set("db", None)
        else:
            keep.append(p.sql(dialect="postgres"))
    return " AND ".join(keep)


# --- the scenario (scenarios.py) ------------------------------------------------------------------------------------------

def _key_value(fam: str, n: int):
    return {"int": n, "uuid": str(uuid.UUID(int=0xC0DE << 64 | n))}.get(fam, f"codecop-k{n}")


def _fresh_value(fam: str, counter) -> object:
    n = next(counter)
    return {"int": 10_000_000 + n, "uuid": str(uuid.uuid4())}.get(fam, f"codecop-r{n}-{uuid.uuid4().hex[:8]}")


def _only(sql: str, params: dict) -> dict:
    return {k: v for k, v in params.items() if re.search(rf"(?<![:\w]):{re.escape(k)}\b", sql)}


def on_conflict_do_nothing(sql: str) -> str:
    body = re.sub(r"\s*;?\s*$", "", sql)
    if re.search(r"\bON\s+CONFLICT\b", body, re.I):
        return body                     # the repository's upsert: the unique index alone makes it conflict
    ret = re.search(r"\s+RETURNING\b.*$", body, re.I | re.S)
    head, tail = (body[:ret.start()], body[ret.start():]) if ret else (body, "")
    return head + " ON CONFLICT DO NOTHING" + tail


def build_scenario(f: dict):
    from .scenarios import Scenario, _admin_run, qi
    t = f.get("table") or "codecop_items"
    hot = int(f.get("hot_rows") or 2)
    gap = float(f.get("gap_ms") if f.get("gap_ms") is not None else 1)
    if not f.get("read_sql"):                    # modelled: the shape on the table's name
        f = {**f, "key_columns": ["k"], "key_families": {"k": "text"}, "read_keys": {"k": "k"}, "insert_keys": {"k": "k"},
             "read_sql": f"SELECT id FROM {qi(t)} WHERE k = :k AND done_at IS NULL LIMIT 1", "insert_sql": f"INSERT INTO {qi(t)} (k) VALUES (:k)",
             "setup": [f"CREATE TABLE {qi(t)} (id bigserial PRIMARY KEY, k text NOT NULL, done_at timestamptz)"],
             "dup_sql": f"SELECT coalesce(sum(n - 1), 0), coalesce(sum(n), 0) FROM (SELECT count(*) AS n FROM {qi(t)} WHERE done_at IS NULL GROUP BY k) s",
             "unique_sql": f"CREATE UNIQUE INDEX codecop_one_per_key ON {qi(t)} (k) WHERE done_at IS NULL"}
    read, insert = f["read_sql"], f["insert_sql"]
    fixed = on_conflict_do_nothing(insert)
    kfam = f["key_families"]
    lock_sql = "SELECT pg_advisory_xact_lock(hashtextextended(:codecop_lock, 0))"
    sessions, ops = int(f.get("sessions") or 8), int(f.get("operations") or 20)
    counter = itertools.count(1)

    def program(mode: str) -> Program:
        def step(s, i, k):
            n = k * hot + s.rng.randrange(hot) + 1          # a fresh key each round, shared by the sessions that draw it
            kv = {c.lower(): _key_value(kfam[c.lower()], n) for c in f["key_columns"]}
            rp = {**(f.get("read_params") or {}), **{p: kv[c.lower()] for p, c in f["read_keys"].items()}}
            stmt = fixed if mode == "unique" else insert
            ip = {**(f.get("insert_params") or {}), **{p: kv[c.lower()] for p, c in f["insert_keys"].items()},
                  **{p: _fresh_value(fam, counter) for p, fam in (f.get("fresh") or {}).items()}}
            if mode == "lock":
                s.begin()
                s.q(lock_sql, {"codecop_lock": f"{t}:{n}"})
            found = s.q(read, _only(read, rp))
            if not found:
                s.call(gap)
                s.q(stmt, _only(stmt, ip))
            if mode == "lock":
                s.commit()
            return True

        def check(c, sessions_):
            row = c.run(f["dup_sql"])[0]
            dups = int(row[0] or 0)
            return {"duplicates": dups, "rows": int(row[1] or 0)}, dups, dups == 0
        return Program(setup=list(f["setup"]), step=step, check=check,
                       before_run=(lambda db: _admin_run(db, [f["unique_sql"]])) if mode == "unique" else None)

    keys = ", ".join(f["key_columns"])
    read_text, insert_text = f.get("read_text") or read, f.get("insert_text") or insert      # as the repository wrote them
    return Scenario("check_then_insert", "postgres", {"before": program("none"), "after": program("unique"), "after_lock": program("lock")},
                    invariant="at most one row per key that the read selects", statements="extracted" if f.get("_extracted") else "modelled",
                    sessions=sessions, operations=ops, think_ms=gap, hot_rows=hot, of=sessions * ops,
                    fix={"change": "unique_key_or_lock",
                         "before": f"{read_text}\n-- none found\n{insert_text}",
                         "after": f"-- either: one row per ({keys}) made a rule of the schema (a schema decision), the insert skips a duplicate\n"
                                  f"{f['unique_sql'].replace('codecop_one_per_key ', '')};\n{on_conflict_do_nothing(insert_text)}\n"
                                  f"-- or: a lock on the key before the read, in one transaction\nBEGIN;\n"
                                  f"{lock_sql.replace(':codecop_lock', 'concat(' + ', '.join([repr(t + ':')] + (f.get('key_texts') or list(f['key_columns']))) + ')')};\n{read_text}\n-- none found\n{insert_text}\nCOMMIT;"},
                    tradeoff="A unique index is a schema decision: it fails rows that exist today (clean them first) and every insert "
                             "checks it; with ON CONFLICT DO NOTHING the code must read the row back when the insert returns none. A lock "
                             "makes requests for one key wait for each other.",
                    compared="rows per key that the read selects")
