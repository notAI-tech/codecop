"""PostgreSQL statement rules of the migration kind: which statements of a migration make readers or writers of a
table wait while they run, and the safe form of each, written by rule (no agent). Text only.

A hit is {rule, table, lock, safe, no_tx, ...}:
  lock    `writes` (SHARE or SHARE ROW EXCLUSIVE: reads go on) or `all` (ACCESS EXCLUSIVE: reads wait too)
  safe    the statement's replacement as steps [(kind, sql)], or None when no safe form is written by rule:
          `tx`    may share a transaction with its neighbours
          `auto`  its own statement, after the transaction before it has committed
          `batch` (kind, sql, left) run again until `left` finds no row: under concurrent writes a batch can change none
                  while rows are still to do
  no_tx   a step cannot run inside a transaction at all (CREATE INDEX CONCURRENTLY)
"""

from __future__ import annotations

import re

NAME = r'(?:"[^"]+"|[A-Za-z_][\w$]*)'
QNAME = rf"(?:{NAME}\s*\.\s*)?{NAME}"
CREATE_TABLE = re.compile(rf"(?is)^\s*CREATE\s+(?:(?:UNLOGGED|TEMP|TEMPORARY)\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?({QNAME})")
CREATE_INDEX = re.compile(rf"(?is)^\s*CREATE\s+(UNIQUE\s+)?INDEX\s+(CONCURRENTLY\s+)?(IF\s+NOT\s+EXISTS\s+)?(?:({NAME})\s+)?ON\s+(?:ONLY\s+)?({QNAME})")
ALTER_TABLE = re.compile(rf"(?is)^\s*ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?({QNAME})\s+(.*)$")
RENAME_TABLE = re.compile(rf"(?is)^\s*RENAME\s+TO\s+({NAME})")
VOLATILE = re.compile(r"(?i)\b(gen_random_uuid|uuid_generate_v\d\w*|random|clock_timestamp|nextval|timeofday|txid_current|"
                      r"uuidv[47]|gen_random_bytes)\s*\(")
ADD_FK = re.compile(rf"(?is)^ADD\s+(?:CONSTRAINT\s+({NAME})\s+)?FOREIGN\s+KEY\s*\(([^)]*)\)\s*REFERENCES\s+({QNAME})\s*(?:\(([^)]*)\))?")
ADD_CHECK = re.compile(rf"(?is)^ADD\s+(?:CONSTRAINT\s+({NAME})\s+)?CHECK\s*\(")
SET_NOT_NULL = re.compile(rf"(?is)^ALTER\s+(?:COLUMN\s+)?({NAME})\s+SET\s+NOT\s+NULL\s*$")
ALTER_TYPE = re.compile(rf"(?is)^ALTER\s+(?:COLUMN\s+)?({NAME})\s+(?:SET\s+DATA\s+)?TYPE\s+(.+)$")
ADD_COLUMN = re.compile(rf"(?is)^ADD\s+(?:COLUMN\s+)?(?:IF\s+NOT\s+EXISTS\s+)?({NAME})\s+(.+)$")
NOT_A_COLUMN = re.compile(r"(?i)^ADD\s+(?:CONSTRAINT|FOREIGN|CHECK|UNIQUE|PRIMARY|EXCLUDE)\b")
# where a column's DEFAULT expression ends
AFTER_DEFAULT = re.compile(r"(?i)\b(?:NOT\s+NULL|NULL|CONSTRAINT|CHECK|UNIQUE|PRIMARY\s+KEY|REFERENCES|GENERATED|COLLATE)\b")
KEYWORDS = {"and", "or", "not", "null", "is", "in", "like", "ilike", "between", "true", "false", "any", "all", "case", "when", "then",
            "else", "end", "similar", "to", "array", "interval", "distinct", "from", "as", "cast", "collate", "escape"}
KEY = "«key»"            # in a batch step: the table's primary key columns, bound where the table is known (lab.py)
RULE_WORDS = {
    "index": "an index built without CONCURRENTLY",
    "unique_index": "a unique index built without CONCURRENTLY",
    "foreign_key": "a foreign key added and checked in one step",
    "check": "a CHECK constraint added and checked in one step",
    "set_not_null": "SET NOT NULL that scans every row",
    "add_column_volatile": "a column added with a default computed per row (the table is rewritten)",
    "add_column_rewrite": "a column added that rewrites the table",
    "alter_type": "a column type change that rewrites the table",
}


def bare(name: str) -> str:
    """`"Email"` -> `Email`, `public.comments` -> `comments`, `Comments` -> `comments` (as PostgreSQL folds it)."""
    last = re.findall(NAME, name or "")[-1:] or [name or ""]
    n = last[0]
    return n[1:-1] if n.startswith('"') else n.lower()


def key(name: str) -> str:
    """The key two spellings of one table share (schema dropped, case folded)."""
    return bare(name).lower()


def ident(name: str) -> str:
    return '"' + name.replace('"', "") + '"'


def split_actions(rest: str) -> list[str]:
    """The comma-separated actions of one ALTER TABLE (commas inside brackets and quotes kept)."""
    parts, depth, cur, quote = [], 0, [], ""
    for ch in rest:
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0 and not quote:
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur).strip())
    return [p for p in parts if p]


def _cols(text: str) -> list[str]:
    return [bare(c.strip()) for c in (text or "").split(",") if c.strip()]


def _default_of(rest: str) -> tuple[str, str] | None:
    """(the DEFAULT expression, the definition without it) of a column definition; None without a DEFAULT."""
    m = re.search(r"(?i)\bDEFAULT\s+", rest)
    if not m:
        return None
    i, depth, quote = m.end(), 0, ""
    while i < len(rest):
        ch = rest[i]
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "'\"":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0 and (ch.isspace() or i == m.end()) and AFTER_DEFAULT.match(rest, i + (1 if ch.isspace() else 0)):
            break
        i += 1
    return rest[m.end():i].strip(), (rest[:m.start()] + " " + rest[i:]).strip()


def _check_name(table: str, action: str) -> str:
    """The name PostgreSQL gives an unnamed CHECK: `<table>_<column>_check` when it reads one column, else `<table>_check`."""
    body = re.sub(r"'(?:[^']|'')*'", "", action[action.index("("):])
    body = re.sub(r"::\s*[\w\s]+?(?=[^\w\s]|$)", "", body)
    names = []
    for m in re.finditer(rf"({NAME})(\s*\()?", body):
        n = bare(m.group(1))
        if m.group(2) or n.lower() in KEYWORDS or n in names:
            continue
        names.append(n)
    return f"{bare(table)}_{names[0]}_check" if len(names) == 1 else f"{bare(table)}_check"


def _not_null_steps(table: str, col: str) -> list[tuple[str, str]]:
    name = ident(f"{bare(table)}_{bare(col)}_not_null"[:63])
    return [("tx", f"ALTER TABLE {table} ADD CONSTRAINT {name} CHECK ({col} IS NOT NULL) NOT VALID"),
            ("auto", f"ALTER TABLE {table} VALIDATE CONSTRAINT {name}"),
            ("tx", f"ALTER TABLE {table} ALTER COLUMN {col} SET NOT NULL"),
            ("tx", f"ALTER TABLE {table} DROP CONSTRAINT {name}")]


def action_hit(table: str, action: str, batch_rows: int = 10000) -> dict | None:
    """The hit of one ALTER TABLE action, or None when no rule of this slice names it."""
    a = action.strip()
    not_valid = bool(re.search(r"(?i)\bNOT\s+VALID\b", a))
    m = ADD_FK.match(a)
    if m:
        if not_valid:
            return None
        cols = _cols(m.group(2))
        name = m.group(1) or ident(f"{bare(table)}_{'_'.join(cols)}_fkey"[:63])
        add = a if m.group(1) else re.sub(r"(?is)^ADD\s+FOREIGN\s+KEY", f"ADD CONSTRAINT {name} FOREIGN KEY", a, count=1)
        return {"rule": "foreign_key", "lock": "writes", "no_tx": False,
                "parent": {"table": re.sub(r"\s+", "", m.group(3)), "columns": _cols(m.group(4) or ""), "child_columns": cols},
                "safe": [("tx", f"ALTER TABLE {table} {add} NOT VALID"), ("auto", f"ALTER TABLE {table} VALIDATE CONSTRAINT {name}")]}
    m = ADD_CHECK.match(a)
    if m:
        if not_valid:
            return None
        name = m.group(1) or ident(_check_name(table, a)[:63])
        add = a if m.group(1) else re.sub(r"(?is)^ADD\s+CHECK", f"ADD CONSTRAINT {name} CHECK", a, count=1)
        return {"rule": "check", "lock": "all", "no_tx": False,
                "safe": [("tx", f"ALTER TABLE {table} {add} NOT VALID"), ("auto", f"ALTER TABLE {table} VALIDATE CONSTRAINT {name}")]}
    m = SET_NOT_NULL.match(a)
    if m:
        return {"rule": "set_not_null", "lock": "all", "no_tx": False, "column": bare(m.group(1)), "safe": _not_null_steps(table, m.group(1))}
    m = ALTER_TYPE.match(a)
    if m:
        return {"rule": "alter_type", "lock": "all", "no_tx": False, "column": bare(m.group(1)), "safe": None}
    if NOT_A_COLUMN.match(a):
        return None
    m = ADD_COLUMN.match(a)
    if not m:
        return None
    col, rest = m.group(1), m.group(2)
    if re.search(r"(?i)\bGENERATED\b|^\s*(?:small|big)?serial\b", rest):
        return {"rule": "add_column_rewrite", "lock": "all", "no_tx": False, "added_column": bare(col), "safe": None}
    d = _default_of(rest)
    if not d or not VOLATILE.search(d[0]):
        return None
    expr, plain = d
    not_null = bool(re.search(r"(?i)\bNOT\s+NULL\b", plain))
    plain = re.sub(r"(?i)\s*\bNOT\s+NULL\b", "", plain).strip()
    if re.search(r"(?i)\b(?:UNIQUE|PRIMARY\s+KEY|REFERENCES|CHECK)\b", plain):
        return {"rule": "add_column_volatile", "lock": "all", "no_tx": False, "added_column": bare(col), "safe": None}
    steps = [("tx", f"ALTER TABLE {table} ADD COLUMN {col} {plain}"),
             ("tx", f"ALTER TABLE {table} ALTER COLUMN {col} SET DEFAULT {expr}"),
             # by key, not by ctid: a row another session updates meanwhile keeps its key, so the batch still reaches it
             ("batch", f"UPDATE {table} SET {col} = {expr} WHERE ({KEY}) IN (SELECT {KEY} FROM {table} WHERE {col} IS NULL "
                       f"LIMIT {int(batch_rows)})", f"SELECT 1 FROM {table} WHERE {col} IS NULL LIMIT 1")]
    return {"rule": "add_column_volatile", "lock": "all", "no_tx": False, "added_column": bare(col),
            "safe": steps + (_not_null_steps(table, col) if not_null else [])}


def analyze(sql: str, batch_rows: int = 10000) -> dict:
    """{creates, renamed, table, hits, safe}: what one statement does to which table. `safe`: the whole statement's safe
    form as steps (the actions no rule names kept as they are), None when a hit has none; absent without a hit."""
    m = CREATE_TABLE.match(sql)
    if m:
        return {"creates": m.group(1), "hits": []}
    m = CREATE_INDEX.match(sql)
    if m:
        table = re.sub(r"\s+", "", m.group(5))
        if m.group(2):
            return {"table": table, "hits": [], "concurrently": True}
        safe = re.sub(r"(?is)^(\s*CREATE\s+(?:UNIQUE\s+)?INDEX\s+)", r"\1CONCURRENTLY ", sql, count=1)
        hit = {"rule": "unique_index" if m.group(1) else "index", "lock": "writes", "no_tx": True, "table": table, "sql": sql,
               "safe": [("auto", safe)]}
        return {"table": table, "hits": [hit], "safe": hit["safe"]}
    m = ALTER_TABLE.match(sql)
    if not m:
        return {"hits": []}
    table = re.sub(r"\s+", "", m.group(1))
    r = RENAME_TABLE.match(m.group(2))
    if r:
        return {"table": table, "renamed": r.group(1), "hits": []}
    hits, steps, whole = [], [], True
    for a in split_actions(m.group(2)):
        h = action_hit(table, a, batch_rows)
        if h is None:
            steps.append(("tx", f"ALTER TABLE {table} {a}"))
            continue
        h.update(table=table, sql=f"ALTER TABLE {table} {a}")
        hits.append(h)
        if h["safe"] is None:
            whole = False
        else:
            steps += h["safe"]
    out = {"table": table, "hits": hits}
    if hits:
        out["safe"] = steps if whole else None
    return out


def fix_lines(hit: dict) -> list[str]:
    return [s[1].replace(KEY, "<primary key>") + ";" + ("   -- repeat until no row is left to fill" if s[0] == "batch" else "")
            for s in hit.get("safe") or []]
