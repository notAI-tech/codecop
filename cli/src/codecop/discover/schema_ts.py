"""Table definitions that TypeScript projects keep outside SQL: Prisma schema files, Drizzle tables
and TypeORM entities.

CREATE TABLE statements (SQL migrations, ClickHouse DDL inside .ts migration files) are already found
by `schema.find_tables`, which scans raw text. This module adds the declarative sources. Each table
carries `indexes` ([{name, columns, unique}]) next to the fields every table has.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .base import read_text

from .base import READ      # the run's size setting: a file over it is listed as skipped, never dropped silently


def read_bytes(path: Path) -> bytes | None:
    try:
        if READ.too_large(path, path.stat().st_size):
            return None
        return path.read_bytes()
    except OSError:
        return None
from .schema import Table

PRISMA_SCALARS = {"String", "Int", "BigInt", "Float", "Decimal", "Boolean", "DateTime", "Json", "Bytes"}
SOURCE_EXTS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")


@dataclass
class TsTable(Table):
    indexes: list[dict] = field(default_factory=list)


def _line(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _balanced(text: str, start: int, open_: str = "(", close: str = ")") -> int:
    """Index just past the bracket that closes the one at `start`, skipping strings and comments. -1 when unbalanced."""
    depth, i, n = 0, start, len(text)
    while i < n:
        c = text[i]
        if c in "'\"`":
            j = i + 1
            while j < n and text[j] != c:
                j += 2 if text[j] == "\\" else 1
            i = j
        elif c == "/" and text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
        elif c == "/" and text.startswith("/*", i):
            j = text.find("*/", i)
            i = n if j < 0 else j + 1
        elif c == open_:
            depth += 1
        elif c == close:
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return -1


def _split_top(text: str) -> list[str]:
    """Split on commas that are not inside brackets or strings."""
    parts, depth, cur, i, n = [], 0, [], 0, len(text)
    while i < n:
        c = text[i]
        if c in "'\"`":
            j = i + 1
            while j < n and text[j] != c:
                j += 2 if text[j] == "\\" else 1
            cur.append(text[i: j + 1])
            i = j + 1
            continue
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        if c == "," and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(c)
        i += 1
    if "".join(cur).strip():
        parts.append("".join(cur))
    return parts


# --------------------------------------------------------------------------------------- Prisma

_PRISMA_BLOCK = re.compile(r"(?m)^[ \t]*(model|enum|type|view)\s+(\w+)\s*\{")
_PRISMA_FIELD = re.compile(r"^\s*(\w+)\s+(Unsupported\(\"[^\"]*\"\)|\w+)(\[\])?(\?)?(.*)$")
_PRISMA_LIST = re.compile(r"\[([^\]]*)\]")


def _prisma_columns(arg: str, colmap: dict[str, str]) -> list[str]:
    m = _PRISMA_LIST.search(arg)
    if not m:
        return []
    out = []
    for part in _split_top(m.group(1)):
        name = re.match(r"\s*(\w+)", part)
        if name:
            out.append(colmap.get(name.group(1), name.group(1)))
    return out


def prisma_tables(files: dict[str, str]) -> list[TsTable]:
    """Models of one Prisma schema (possibly several files) as tables: @@map / @map names, @@index, @@unique, @@id."""
    blocks: list[tuple[str, str, str, int, str]] = []       # (kind, name, file, line, body)
    for rel, text in files.items():
        for m in _PRISMA_BLOCK.finditer(text):
            end = text.find("\n}", m.end())
            if end < 0:
                continue
            blocks.append((m.group(1), m.group(2), rel, _line(text, m.start()), text[m.end(): end]))
    enums = {name for kind, name, *_ in blocks if kind == "enum"}
    composites = {name for kind, name, *_ in blocks if kind == "type"}
    out: list[TsTable] = []
    for kind, name, rel, line, body in blocks:
        if kind != "model":
            continue
        table = TsTable(name=name, defined_at=[f"{rel}:{line}"])
        colmap: dict[str, str] = {}
        attrs: list[str] = []
        pk: list[str] = []
        for raw in body.split("\n"):
            text = raw.split("//")[0].strip()
            if not text:
                continue
            if text.startswith("@@"):
                attrs.append(text)
                continue
            m = _PRISMA_FIELD.match(text)
            if not m:
                continue
            fname, ftype, is_list, optional, rest = m.groups()
            base = ftype.split("(")[0]
            if base not in PRISMA_SCALARS and base not in enums and base != "Unsupported" and base not in composites:
                continue        # a relation field: no column of its own
            mapped = re.search(r"@map\(\s*\"([^\"]+)\"", rest)
            column = mapped.group(1) if mapped else fname
            colmap[fname] = column
            native = re.search(r"@db\.(\w+(?:\([^)]*\))?)", rest)
            ctype = (native.group(1) if native else ftype) + ("[]" if is_list else "") + ("" if optional or is_list else " NOT NULL")
            table.columns.append({"name": column, "type": ctype})
            if re.search(r"@id\b", rest):
                pk.append(column)
            if re.search(r"@unique\b", rest):
                table.indexes.append({"name": "", "columns": [column], "unique": True})
        schema = ""
        for a in attrs:
            head, _, arg = a.partition("(")
            if head == "@@map":
                mm = re.search(r"\"([^\"]+)\"", arg)
                if mm:
                    table.name = mm.group(1)
            elif head == "@@schema":
                mm = re.search(r"\"([^\"]+)\"", arg)
                schema = mm.group(1) if mm else ""
            elif head in ("@@index", "@@unique", "@@fulltext"):
                cols = _prisma_columns(arg, colmap)
                named = re.search(r"\b(?:map|name)\s*:\s*\"([^\"]+)\"", arg)
                if cols:
                    table.indexes.append({"name": named.group(1) if named else "", "columns": cols, "unique": head == "@@unique"})
            elif head == "@@id":
                pk = _prisma_columns(arg, colmap)
        table.primary_key = ", ".join(pk)
        if schema and schema != "public":
            table.name = f"{schema}.{table.name}"
        if table.columns:
            out.append(table)
    return out


# --------------------------------------------------------------------------------------- Drizzle

_DRIZZLE_TABLE = re.compile(
    r"\b(?:pgTable|mysqlTable|sqliteTable|singlestoreTable|\w+[sS]chema\.table|table)\s*\(\s*(['\"`])([\w.$-]+)\1\s*,\s*(?=\{)")
_DRIZZLE_COLUMN = re.compile(r"^\s*(?:['\"]?)([\w$]+)(?:['\"]?)\s*:\s*([\w.$]+)\s*(?:<[^>]*>)?\(\s*(?:(['\"`])([^'\"`]*)\3)?")
_DRIZZLE_INDEX = re.compile(
    r"\b(uniqueIndex|index|unique|primaryKey)\s*\(\s*(?:(['\"`])([^'\"`]*)\2)?[^)]*\)\s*(?:\.using\([^)]*\)\s*)?\.on\s*\(")


def drizzle_tables(rel: str, text: str) -> list[TsTable]:
    """`pgTable("name", { col: type("db_name") ... }, (t) => [index("i").on(t.col)])`."""
    out: list[TsTable] = []
    if "Table(" not in text and ".table(" not in text:
        return out
    for m in _DRIZZLE_TABLE.finditer(text):
        end = _balanced(text, m.end(), "{", "}")
        if end < 0:
            continue
        table = TsTable(name=m.group(2), defined_at=[f"{rel}:{_line(text, m.start())}"])
        keymap: dict[str, str] = {}
        pk: list[str] = []
        for part in _split_top(text[m.end() + 1: end - 1]):
            part = re.sub(r"^(?:\s*(?://[^\n]*|/\*.*?\*/))+", "", part, flags=re.S)
            cm = _DRIZZLE_COLUMN.match(part)
            if not cm:
                continue
            key, ctype, _, db_name = cm.groups()
            column = db_name if db_name and re.fullmatch(r"[\w$]+", db_name) else key
            keymap[key] = column
            table.columns.append({"name": column, "type": ctype.split(".")[-1]})
            if ".primaryKey(" in part:
                pk.append(column)
            if re.search(r"\.unique\(", part):
                table.indexes.append({"name": "", "columns": [column], "unique": True})
        if not table.columns:
            continue
        # the optional third argument: indexes and constraints
        call_end = _balanced(text, text.find("(", m.start()), "(", ")")
        tail = text[end: call_end] if call_end > end else ""
        for im in _DRIZZLE_INDEX.finditer(tail):
            close = _balanced(tail, im.end() - 1, "(", ")")
            if close < 0:
                continue
            cols = [keymap.get(c, c) for c in re.findall(r"\b\w+\.([\w$]+)", tail[im.end(): close - 1])]
            if not cols:
                continue
            if im.group(1) == "primaryKey":
                pk = cols
            else:
                table.indexes.append({"name": im.group(3) or "", "columns": cols, "unique": im.group(1) in ("uniqueIndex", "unique")})
        pkm = re.search(r"\bprimaryKey\s*\(\s*\{[^}]*columns\s*:\s*\[([^\]]*)\]", tail)
        if pkm:
            pk = [keymap.get(c, c) for c in re.findall(r"\b\w+\.([\w$]+)", pkm.group(1))]
        table.primary_key = ", ".join(pk)
        out.append(table)
    return out


# --------------------------------------------------------------------------------------- TypeORM

_COLUMN_DECORATORS = {"Column", "PrimaryColumn", "PrimaryGeneratedColumn", "CreateDateColumn", "UpdateDateColumn",
                      "DeleteDateColumn", "VersionColumn", "ObjectIdColumn", "Generated"}
_PRIMARY_DECORATORS = {"PrimaryColumn", "PrimaryGeneratedColumn", "ObjectIdColumn"}


def _snake(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", name).lower()


def typeorm_tables(rel: str, text: str) -> list[TsTable]:
    """`@Entity("name") class X { @Column({ name: "db_name" }) prop: string }` with @Index and @Unique."""
    if "@Entity(" not in text:
        return []
    from tree_sitter import Parser

    from .typescript import _txt, _unwrap, call_args, decode_string, language_for, object_pairs

    def dec_parts(dec) -> tuple[str, list, dict]:
        inner = dec.named_children[0] if dec.named_children else None
        if inner is None:
            return "", [], {}
        if inner.type != "call_expression":
            return _txt(inner), [], {}
        args = [_unwrap(a) for a in call_args(inner)]
        kw: dict = {}
        for a in args:
            if a is not None and a.type == "object":
                kw.update(object_pairs(a))
        return _txt(inner.child_by_field_name("function")), args, kw

    def text_of(node) -> str:
        node = _unwrap(node)
        if node is None:
            return ""
        return decode_string(node) if node.type in ("string", "template_string") else ""

    def decorators(node) -> list:
        out = [c for c in node.children if c.type == "decorator"]
        prev = node.prev_named_sibling
        while prev is not None and prev.type in ("decorator", "comment"):
            if prev.type == "decorator":
                out.append(prev)
            prev = prev.prev_named_sibling
        return out

    src = text.encode("utf-8")
    tree = Parser(language_for(rel)).parse(src)
    out: list[TsTable] = []
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        if node.type not in ("class_declaration", "abstract_class_declaration"):
            if node.type in ("program", "export_statement", "statement_block"):
                stack.extend(node.children)
            continue
        decs = [c for c in node.children if c.type == "decorator"]
        if node.parent is not None and node.parent.type == "export_statement":
            decs += [c for c in node.parent.children if c.type == "decorator"]
        entity = None
        class_indexes: list[tuple[str, list, dict]] = []
        for d in decs:
            name, args, kw = dec_parts(d)
            if name == "Entity":
                entity = (args, kw)
            elif name in ("Index", "Unique"):
                class_indexes.append((name, args, kw))
        if entity is None:
            continue
        args, kw = entity
        cls = _txt(node.child_by_field_name("name"))
        tname = text_of(args[0]) if args and args[0] is not None and args[0].type in ("string", "template_string") else text_of(kw.get("name"))
        table = TsTable(name=tname or _snake(cls), defined_at=[f"{rel}:{node.start_point[0] + 1}"],
                        name_basis="sql" if tname else "constant")
        propmap: dict[str, str] = {}
        pk: list[str] = []
        body = node.child_by_field_name("body")
        for member in (body.named_children if body is not None else ()):
            if member.type != "public_field_definition":
                continue
            prop = _txt(member.child_by_field_name("name"))
            column, ctype, is_column, field_indexes = prop, "", False, []
            for d in decorators(member):
                name, dargs, dkw = dec_parts(d)
                if name in _COLUMN_DECORATORS:
                    is_column = True
                    column = text_of(dkw.get("name")) or column
                    ctype = text_of(dkw.get("type")) or (text_of(dargs[0]) if dargs and dargs[0] is not None else "") or ctype
                    if name in _PRIMARY_DECORATORS or _txt(dkw.get("primary")) == "true":
                        pk.append(prop)
                elif name in ("Index", "Unique"):
                    field_indexes.append((name, dargs, dkw))
            if not is_column:
                continue
            if not ctype:
                typ = member.child_by_field_name("type")
                ctype = _txt(typ).lstrip(": ").strip() if typ is not None else ""
            propmap[prop] = column
            table.columns.append({"name": column, "type": ctype[:60]})
            for name, dargs, dkw in field_indexes:
                iname = text_of(dargs[0]) if dargs and dargs[0] is not None else ""
                table.indexes.append({"name": iname, "columns": [column],
                                      "unique": name == "Unique" or _txt(dkw.get("unique")) == "true"})
        for name, dargs, dkw in class_indexes:
            iname, cols = "", []
            for a in dargs:
                if a is None:
                    continue
                if a.type in ("string", "template_string") and not iname:
                    iname = text_of(a)
                elif a.type == "array":
                    cols = [propmap.get(text_of(e), text_of(e)) for e in a.named_children if text_of(e)]
            if cols:
                table.indexes.append({"name": iname, "columns": cols, "unique": name == "Unique" or _txt(dkw.get("unique")) == "true"})
        table.primary_key = ", ".join(propmap.get(p, p) for p in pk)
        if table.columns:
            out.append(table)
    return out


# --------------------------------------------------------------------------------------- driver

def find_tables(root: Path, files: list[str]) -> list[TsTable]:
    out: list[TsTable] = []
    # Prisma: the .prisma files of one directory tree form one schema (multi-file schemas)
    groups: dict[str, dict[str, str]] = {}
    for f in files:
        if not f.endswith(".prisma"):
            continue
        text = read_text(root / f)
        if text is None:
            continue
        d = f.rpartition("/")[0]
        home = next((g for g in groups if d == g or d.startswith(g + "/") or g.startswith(d + "/") or (not g and not d)), None)
        groups.setdefault(home if home is not None else d, {})[f] = text
    for schema_files in groups.values():
        try:
            out.extend(prisma_tables(schema_files))
        except Exception:       # one odd schema must not stop the inventory
            continue
    from .orm_ts_schema import KyselySchema
    kysely = KyselySchema()
    from . import orm_ts_knex, orm_ts_sequelize
    sequelize = orm_ts_sequelize.Library(None, root, files, None)     # Sequelize models: classes, init(), define()
    knex = orm_ts_knex.KnexSchema()                                     # knex.schema.createTable(...) migrations
    for f in files:
        if not f.endswith(SOURCE_EXTS) or f.endswith(".d.ts"):
            continue
        head = read_bytes(root / f)         # the existing size setting applies
        if head is None:
            continue
        drizzle = b"drizzle-orm" in head and b"Table(" in head
        typeorm = b"@Entity(" in head
        if kysely.wants(head):          # Kysely migrations: db.schema.createTable(...) (orm_ts_schema.py)
            try:
                kysely.add(f, head)
            except Exception:
                pass
        if b"sequelize" in head:
            try:
                sequelize.wants(f, head, frozenset())
            except Exception:
                pass
        if knex.wants(head):
            try:
                knex.add(f, head)
            except Exception:
                pass
        if not drizzle and not typeorm:
            continue
        text = head.decode("utf-8", "replace")
        try:
            if drizzle:
                out.extend(drizzle_tables(f, text))
            if typeorm:
                out.extend(typeorm_tables(f, text))
        except Exception:
            continue
    sequelize.prepare({})
    return out + kysely.tables() + sequelize.tables() + knex.tables()
