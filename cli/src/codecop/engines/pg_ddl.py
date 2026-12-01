"""Reading Postgres DDL as text: split a script, parse a table and its indexes, strip what a sandbox cannot honour.

No server needed. The sandbox uses it to build tables, access_postgres.py to line
indexes up with a query's filters.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..discover.schema import _balanced, _split_top

IDENT = r'(?:"[^"]+"|[A-Za-z_][\w$]*)'
QNAME = rf"(?:{IDENT}\.)?{IDENT}"
CREATE_TABLE = re.compile(
    rf"^\s*CREATE\s+(?:(?:GLOBAL\s+|LOCAL\s+)?(?:TEMP|TEMPORARY)\s+|UNLOGGED\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?({QNAME})", re.I)
CREATE_INDEX = re.compile(
    rf"^\s*CREATE\s+(UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?(?:({IDENT})\s+)?ON\s+(?:ONLY\s+)?({QNAME})"
    r"\s*(?:USING\s+(\w+)\s*)?\(", re.I)
CONSTRAINT_HEAD = re.compile(rf"^\s*(?:CONSTRAINT\s+({IDENT})\s+)?(PRIMARY\s+KEY|UNIQUE|FOREIGN\s+KEY|CHECK|EXCLUDE)\b", re.I)
INLINE_REFERENCES = re.compile(
    rf"\s+REFERENCES\s+{QNAME}(?:\s*\([^)]*\))?"
    r"(?:\s+MATCH\s+\w+|\s+ON\s+(?:DELETE|UPDATE)\s+(?:CASCADE|RESTRICT|NO\s+ACTION|SET\s+(?:NULL|DEFAULT)(?:\s*\([^)]*\))?)"
    r"|\s+(?:NOT\s+)?DEFERRABLE|\s+INITIALLY\s+(?:DEFERRED|IMMEDIATE))*", re.I)
TYPE_END = re.compile(
    r"\s+(?:NOT\s+NULL|NULL|DEFAULT|PRIMARY\s+KEY|UNIQUE|REFERENCES|CHECK|CONSTRAINT|GENERATED|COLLATE|STORAGE|COMPRESSION)\b", re.I)


def unquote(name: str) -> str:
    """public."Users" -> public.Users; unquoted names fold to lower case, as the server does."""
    return ".".join(p[1:-1] if p.startswith('"') else p.lower() for p in re.findall(IDENT, name))


def short(name: str) -> str:
    return unquote(name).split(".")[-1]


def split_statements(script: str) -> list[str]:
    """Split on top-level semicolons. Strings, quoted names, dollar quotes and comments are respected; comments are dropped."""
    out, cur, i, n = [], [], 0, len(script)
    while i < n:
        c = script[i]
        two = script[i:i + 2]
        if two == "--":
            j = script.find("\n", i)
            i = n if j < 0 else j
            continue
        if two == "/*":
            j = script.find("*/", i + 2)
            i = n if j < 0 else j + 2
            cur.append(" ")
            continue
        if c in "'\"":
            j = i + 1
            while j < n:
                if script[j] == c:
                    if script[j:j + 2] == c * 2:
                        j += 2
                        continue
                    break
                j += 1
            cur.append(script[i:j + 1])
            i = j + 1
            continue
        if c == "$":
            m = re.match(r"\$\w*\$", script[i:])
            if m:
                j = script.find(m.group(0), i + len(m.group(0)))
                j = n if j < 0 else j + len(m.group(0))
                cur.append(script[i:j])
                i = j
                continue
        if c == ";":
            stmt = "".join(cur).strip()
            if stmt:
                out.append(stmt)
            cur = []
        else:
            cur.append(c)
        i += 1
    stmt = "".join(cur).strip()
    if stmt:
        out.append(stmt)
    return out


def statement_kind(stmt: str) -> str:
    """table | index | unique_index | type | schema | function | extension | sequence | alter | comment | other."""
    head = re.sub(r"\s+", " ", stmt.strip()[:160]).upper()
    if CREATE_TABLE.match(stmt):
        return "table"
    if re.match(r"CREATE UNIQUE INDEX\b", head):
        return "unique_index"
    if re.match(r"CREATE INDEX\b", head):
        return "index"
    if re.match(r"CREATE (TYPE|DOMAIN)\b", head):
        return "type"
    if re.match(r"CREATE SCHEMA\b", head):
        return "schema"
    if re.match(r"CREATE (OR REPLACE )?FUNCTION\b", head):
        return "function"
    if re.match(r"CREATE EXTENSION\b", head):
        return "extension"
    if re.match(r"CREATE SEQUENCE\b", head):
        return "sequence"
    if re.match(r"ALTER TABLE\b", head):
        return "alter"
    if re.match(r"(COMMENT ON|SET |RESET |BEGIN|COMMIT|START TRANSACTION)", head):
        return "comment"
    return "other"


def _body(stmt: str) -> tuple[int, int]:
    """(start, end) of the parenthesised column list of a CREATE TABLE, or (-1, -1) (PARTITION OF without one, CREATE TABLE AS)."""
    m = CREATE_TABLE.match(stmt)
    if not m:
        return -1, -1
    rest = stmt[m.end():]
    if not rest.lstrip().startswith("("):
        return -1, -1
    start = m.end() + rest.index("(")
    end = _balanced(stmt, start)
    return (start, end) if end > 0 else (-1, -1)


def strip_constraints(stmt: str) -> tuple[str, list[str]]:
    """Remove foreign keys, CHECK and EXCLUDE constraints from a CREATE TABLE.

    Generated data does not honour them and they never make a read cheaper. Returns the
    statement and one note per kind removed."""
    start, end = _body(stmt)
    if start < 0:
        return stmt, []
    kept, counts = [], {"foreign key": 0, "check": 0, "exclude": 0}
    for part in _split_top(stmt[start + 1:end - 1]):
        m = CONSTRAINT_HEAD.match(part)
        kind = re.sub(r"\s+", " ", m.group(2)).lower() if m else ""
        if kind in counts:
            counts[kind] += 1
            continue
        part, n = INLINE_REFERENCES.subn("", part)
        counts["foreign key"] += n
        while True:
            c = re.search(r"\s+(?:CONSTRAINT\s+" + IDENT + r"\s+)?CHECK\s*\(", part, re.I)
            if not c or CONSTRAINT_HEAD.match(part):
                break
            close = _balanced(part, c.end() - 1)
            if close < 0:
                break
            tail = re.sub(r"^\s+NO\s+INHERIT\b", "", part[close:], flags=re.I)
            part = part[:c.start()] + tail
            counts["check"] += 1
        kept.append(part)
    notes = [f"{n} {kind} constraint{'s' if n > 1 else ''} left out" for kind, n in counts.items() if n]
    return stmt[:start + 1] + ",".join(kept) + stmt[end - 1:], notes


@dataclass
class IndexColumn:
    text: str                 # as written, without direction or operator class
    column: str = ""          # the plain column name, "" for an expression
    desc: bool = False
    opclass: str = ""


@dataclass
class Index:
    name: str
    table: str
    method: str = "btree"
    unique: bool = False
    primary: bool = False
    columns: list[IndexColumn] = field(default_factory=list)
    include: list[str] = field(default_factory=list)
    where: str = ""


@dataclass
class PgTable:
    name: str
    columns: dict[str, str] = field(default_factory=dict)      # name -> type as written
    partition_by: str = ""
    partition_of: str = ""
    indexes: list[Index] = field(default_factory=list)


def _index_column(text: str) -> IndexColumn:
    text = text.strip()
    desc = bool(re.search(r"\bDESC\b", text, re.I))
    core = re.sub(r"\s+(?:ASC|DESC)\b|\s+NULLS\s+(?:FIRST|LAST)\b", "", text, flags=re.I).strip()
    core = re.sub(r"\s+COLLATE\s+\S+", "", core, flags=re.I).strip()
    opclass = ""
    if not core.startswith("("):
        m = re.match(rf"^({IDENT})\s+([A-Za-z_][\w.]*)$", core)
        if m:
            core, opclass = m.group(1), m.group(2)
    else:
        m = re.match(r"^(\(.*\))\s+([A-Za-z_][\w.]*)$", core, re.S)
        if m and _balanced(core, 0) == len(m.group(1)):
            core, opclass = m.group(1), m.group(2)
    plain = re.fullmatch(IDENT, core)
    return IndexColumn(text=core, column=unquote(core) if plain else "", desc=desc, opclass=opclass)


def parse_index(stmt: str) -> Index | None:
    m = CREATE_INDEX.match(stmt)
    if not m:
        return None
    start = m.end() - 1
    end = _balanced(stmt, start)
    if end < 0:
        return None
    cols = [_index_column(p) for p in _split_top(stmt[start + 1:end - 1]) if p.strip()]
    rest = stmt[end:]
    include: list[str] = []
    inc = re.search(r"\bINCLUDE\s*\(", rest, re.I)
    if inc:
        close = _balanced(rest, inc.end() - 1)
        if close > 0:
            include = [unquote(p.strip()) for p in _split_top(rest[inc.end():close - 1]) if p.strip()]
            rest = rest[close:]
    where = re.search(r"\bWHERE\s+(.+)$", rest, re.I | re.S)
    table = unquote(m.group(3))
    name = unquote(m.group(2)) if m.group(2) else f"{table.split('.')[-1]}_{'_'.join(c.column or 'expr' for c in cols)}_idx"
    return Index(name=name, table=table, method=(m.group(4) or "btree").lower(), unique=bool(m.group(1)), columns=cols,
                 include=include, where=re.sub(r"\s+", " ", where.group(1)).strip().rstrip(";") if where else "")


def _paren_list(text: str) -> list[str]:
    start = text.find("(")
    end = _balanced(text, start) if start >= 0 else -1
    return [p.strip() for p in _split_top(text[start + 1:end - 1])] if end > 0 else []


def parse_table(stmt: str) -> PgTable | None:
    m = CREATE_TABLE.match(stmt)
    if not m:
        return None
    t = PgTable(name=unquote(m.group(1)))
    start, end = _body(stmt)
    tail = stmt[end:] if end > 0 else stmt[m.end():]
    of = re.search(rf"\bPARTITION\s+OF\s+({QNAME})", stmt[m.end():(start if start > 0 else None)] or "", re.I)
    if of:
        t.partition_of = unquote(of.group(1))
    part = re.search(r"\bPARTITION\s+BY\s+(\w+\s*\(.*)$", tail, re.I | re.S)
    if part:
        text = part.group(1)
        close = _balanced(text, text.index("("))
        t.partition_by = re.sub(r"\s+", " ", text[:close] if close > 0 else text).strip()
    if start < 0:
        return t
    short_name = t.name.split(".")[-1]
    for part_text in _split_top(stmt[start + 1:end - 1]):
        part_text = part_text.strip()
        if not part_text or re.match(r"LIKE\b", part_text, re.I):
            continue
        head = CONSTRAINT_HEAD.match(part_text)
        if head:
            kind = re.sub(r"\s+", " ", head.group(2)).upper()
            if kind in ("PRIMARY KEY", "UNIQUE"):
                inc = re.search(r"\bINCLUDE\s*\((.*?)\)", part_text[head.end():], re.I | re.S)
                first = part_text[head.end():]
                first = first[:_balanced(first, first.index("("))] if "(" in first else ""
                cols = [unquote(c) for c in _paren_list(first)]
                name = unquote(head.group(1)) if head.group(1) else (
                    f"{short_name}_pkey" if kind == "PRIMARY KEY" else f"{short_name}_{'_'.join(cols)}_key")
                t.indexes.append(Index(name=name, table=t.name, unique=True, primary=kind == "PRIMARY KEY",
                                       columns=[IndexColumn(text=c, column=c) for c in cols],
                                       include=[unquote(c.strip()) for c in inc.group(1).split(",")] if inc else []))
            continue
        cm = re.match(rf"^({IDENT})\s+(.*)$", part_text, re.S)
        if not cm:
            continue
        col, rest = unquote(cm.group(1)), cm.group(2)
        stop = TYPE_END.search(" " + rest)
        t.columns[col] = re.sub(r"\s+", " ", rest[:stop.start() - 1] if stop else rest).strip()
        if re.search(r"\bPRIMARY\s+KEY\b", rest, re.I):
            t.indexes.append(Index(name=f"{short_name}_pkey", table=t.name, unique=True, primary=True,
                                   columns=[IndexColumn(text=col, column=col)]))
        elif re.search(r"\bUNIQUE\b", rest, re.I):
            t.indexes.append(Index(name=f"{short_name}_{col}_key", table=t.name, unique=True,
                                   columns=[IndexColumn(text=col, column=col)]))
    return t


REFERENCES = re.compile(rf"\bREFERENCES\s+({QNAME})\s*(\([^)]*\))?", re.I)
ALTER_ADD = re.compile(rf"\s*ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?({QNAME})\s+ADD\s+(.*)$", re.I | re.S)


def _names(text: str) -> list[str]:
    return [unquote(p) for p in _paren_list(text) if re.fullmatch(IDENT, p.strip())]


def foreign_keys(create_sql: str) -> list[dict]:
    """Every foreign key a definition script declares: [{table, columns, parent, parent_columns}].

    Inline `col type REFERENCES p (id)`, table-level `FOREIGN KEY (a, b) REFERENCES p (x, y)` and
    `ALTER TABLE t ADD [CONSTRAINT n] FOREIGN KEY ...`. A reference without a column list points at the parent's
    primary key: `parent_columns` is then empty and the caller fills it from the parent's definition."""
    out: list[dict] = []

    def add(table: str, columns: list[str], text: str) -> None:
        m = REFERENCES.search(text)
        if m and columns:
            out.append({"table": table, "columns": columns, "parent": unquote(m.group(1)),
                        "parent_columns": _names(m.group(2)) if m.group(2) else []})

    for stmt in split_statements(create_sql):
        kind = statement_kind(stmt)
        if kind == "table":
            m = CREATE_TABLE.match(stmt)
            start, end = _body(stmt)
            if start < 0:
                continue
            table = unquote(m.group(1))
            for part in _split_top(stmt[start + 1:end - 1]):
                part = part.strip()
                head = CONSTRAINT_HEAD.match(part)
                if head:
                    if re.sub(r"\s+", " ", head.group(2)).upper() == "FOREIGN KEY":
                        add(table, _names(part[head.end():]), part)
                    continue
                cm = re.match(rf"^({IDENT})\s+", part)
                if cm and not re.match(r"LIKE\b", part, re.I):
                    add(table, [unquote(cm.group(1))], part)
        elif kind == "alter":
            m = ALTER_ADD.match(stmt)
            head = CONSTRAINT_HEAD.match(m.group(2)) if m else None
            if head and re.sub(r"\s+", " ", head.group(2)).upper() == "FOREIGN KEY":
                add(unquote(m.group(1)), _names(m.group(2)[head.end():]), m.group(2))
    return out


def check_constraints(create_sql: str) -> list[dict]:
    """Every CHECK a definition script declares: [{table, expr}], the expression as written, without its parentheses."""
    out: list[dict] = []

    def collect(table: str, text: str) -> None:
        pos = 0
        while True:
            c = re.compile(r"\bCHECK\s*\(", re.I).search(text, pos)
            if not c:
                return
            close = _balanced(text, c.end() - 1)
            if close < 0:
                return
            out.append({"table": table, "expr": " ".join(text[c.end():close - 1].split())})
            pos = close

    for stmt in split_statements(create_sql):
        kind = statement_kind(stmt)
        if kind == "table":
            start, end = _body(stmt)
            if start >= 0:
                table = unquote(CREATE_TABLE.match(stmt).group(1))
                for part in _split_top(stmt[start + 1:end - 1]):
                    collect(table, part)
        elif kind == "alter":
            m = ALTER_ADD.match(stmt)
            if m and re.search(r"\bCHECK\s*\(", m.group(2), re.I):
                collect(unquote(m.group(1)), m.group(2))
    return out


NUMBER = r"-?\d+(?:\.\d+)?"
_COL = rf"\(*\s*({IDENT})\s*\)*(?:::[\w ]+?)?\)*"


def check_domain(expr: str) -> dict | None:
    """What a simple CHECK allows for one column: {column, values} | {column, min, max, min_open, max_open} |
    {column, max_length}; None for anything else (it is then verified after the load, not generated for).

    Reads the shapes migrations write and the ones pg_get_constraintdef prints: `c IN ('a', 'b')`,
    `c = ANY (ARRAY['a', 'b'])`, `c >= 0`, `c > 0 AND c <= 10`, `c BETWEEN 1 AND 5`, `length(c) <= 40`."""
    text = " ".join(expr.split())
    while text.startswith("(") and _balanced(text, 0) == len(text):
        text = text[1:-1].strip()
    m = re.fullmatch(rf"{_COL}\s+IN\s*\((.*)\)", text, re.I | re.S) or \
        re.fullmatch(rf"{_COL}\s*=\s*ANY\s*\(\s*\(?\s*ARRAY\s*\[(.*?)\]\s*\)?(?:::[\w \[\]]+)?\s*\)", text, re.I | re.S)
    if m:
        values = []
        for part in _split_top(m.group(2)):
            v = re.fullmatch(rf"\s*\(?\s*(?:'((?:[^']|'')*)'|({NUMBER}))\s*\)?(?:::[\w \[\]]+)?\s*\)?", part)
            if not v:
                return None
            values.append(v.group(1).replace("''", "'") if v.group(1) is not None else v.group(2))
        return {"column": unquote(m.group(1)), "values": values} if values else None
    m = re.fullmatch(rf"(?:char_|character_)?length\s*\(\s*({IDENT})\s*\)\s*(<=|<)\s*(\d+)", text, re.I)
    if m:
        return {"column": unquote(m.group(1)), "max_length": int(m.group(3)) - (1 if m.group(2) == "<" else 0)}
    m = re.fullmatch(rf"{_COL}\s+BETWEEN\s+\(?({NUMBER})\)?\s+AND\s+\(?({NUMBER})\)?", text, re.I)
    if m:
        return {"column": unquote(m.group(1)), "min": float(m.group(2)), "max": float(m.group(3)), "min_open": False, "max_open": False}
    out: dict = {}
    for piece in re.split(r"\s+AND\s+", text, flags=re.I):
        piece = piece.strip()
        while piece.startswith("(") and _balanced(piece, 0) == len(piece):
            piece = piece[1:-1].strip()
        m = re.fullmatch(rf"{_COL}\s*(>=|>|<=|<)\s*\(?({NUMBER})\)?(?:::[\w ]+)?", piece)
        if not m or out.get("column", unquote(m.group(1))) != unquote(m.group(1)):
            return None
        out["column"] = unquote(m.group(1))
        side = "min" if m.group(2).startswith(">") else "max"
        out[side], out[side + "_open"] = float(m.group(3)), len(m.group(2)) == 1
    return out or None


def parse_definition(create_sql: str, name: str = "") -> PgTable:
    """The table called `name` (or the first one) with every index the script gives it.

    Indexes declared on a partition parent or by ALTER TABLE ... ADD PRIMARY KEY / UNIQUE count too."""
    tables: list[PgTable] = []
    indexes: list[Index] = []
    for stmt in split_statements(create_sql):
        kind = statement_kind(stmt)
        if kind == "table":
            t = parse_table(stmt)
            if t:
                tables.append(t)
        elif kind in ("index", "unique_index"):
            ix = parse_index(stmt)
            if ix:
                indexes.append(ix)
        elif kind == "alter":
            m = re.match(rf"\s*ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?({QNAME})\s+ADD\s+(.*)$", stmt, re.I | re.S)
            head = CONSTRAINT_HEAD.match(m.group(2)) if m else None
            if head and re.sub(r"\s+", " ", head.group(2)).upper() in ("PRIMARY KEY", "UNIQUE"):
                table = unquote(m.group(1))
                cols = [unquote(c) for c in _paren_list(m.group(2)[head.end():])]
                primary = "PRIMARY" in head.group(2).upper()
                iname = unquote(head.group(1)) if head.group(1) else f"{table.split('.')[-1]}_{'pkey' if primary else '_'.join(cols) + '_key'}"
                indexes.append(Index(name=iname, table=table, unique=True, primary=primary,
                                     columns=[IndexColumn(text=c, column=c) for c in cols]))
    # `name` may have lost its quotes on the way here ("Event" arrives as Event): compare without regard to case
    want = name.replace('"', "").split(".")[-1].lower() if name else ""
    main = next((t for t in tables if t.name.split(".")[-1].lower() == want and not t.partition_of), None) or \
        next((t for t in tables if not t.partition_of), None) or (tables[0] if tables else PgTable(name=unquote(name) if name else ""))
    seen = {ix.name for ix in main.indexes}
    for ix in indexes:
        if ix.table.split(".")[-1] == main.name.split(".")[-1] and ix.name not in seen:
            main.indexes.append(ix)
            seen.add(ix.name)
    return main
