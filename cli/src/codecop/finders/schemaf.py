"""Finders that compare the schema or the settings with the code that uses them.

zero_default: a Go struct field (GORM) whose column has a database default other than the language's zero value, with no
`default:` tag and not a pointer: a create writes the zero value over the default.
soft_delete_unique: a table or model with a soft-delete column and a unique key that is not limited to live rows.
config_unused: a limit-like setting loaded (env, settings class, config struct) that no code reads; a deadline-like
column (ends_at, expires_at) that the code writes but never compares.
"""

from __future__ import annotations

import re

from . import place
from .src import Src

CREATE_TABLE = re.compile(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[\"`]?(?:\w+\.)?[\"`]?(\w+)[\"`]?\s*\(", re.I)
COL_DEFAULT = re.compile(r"^[ \t]*[\"`]?(\w+)[\"`]?[ \t]+[^\n]*?\bDEFAULT\s+('(?:[^']*)'|true|false|-?\d+(?:\.\d+)?)", re.I | re.M)
ALTER_DEFAULT = re.compile(r"ALTER\s+TABLE\s+[\"`]?(?:\w+\.)?(\w+)[\"`]?\s+(?:ADD|ALTER)\s+(?:COLUMN\s+)?[\"`]?(\w+)[\"`]?[^;]*?\bDEFAULT\s+"
                           r"('(?:[^']*)'|true|false|-?\d+(?:\.\d+)?)", re.I)
ZERO = {"''", "false", "0", "0.0", "'0'"}
GO_STRUCT = re.compile(r"^type\s+(\w+)\s+struct\s*\{", re.M)
GO_FIELD = re.compile(r"^[ \t]*([A-Z]\w*)[ \t]+(\*?)([\w.\[\]]+)[ \t]*(`[^`]*`)?", re.M)
SOFT = re.compile(r"(?i)\b(deleted_?at|is_?deleted|archived_?at|deletedAt|removed_?at)\b")
LIMIT_WORD = re.compile(r"(?i)(max|min|limit|ttl|timeout|age|window|threshold|interval|expir|retention|rate|cap\b|quota|size|"
                        r"days|hours|minutes|seconds|tolerance|skew|grace|attempts|retries|lead|horizon|bound|future|past)")
DEADLINE = re.compile(r"(?i)^(?:\w*_)?(?:ends?_?at|expires?_?at|expiry|expiration\w*|deadline|valid_?(?:to|until)|until|trial_?ends?\w*|"
                      r"\w*EndsAt|\w*ExpiresAt|\w*Until|due_?(?:at|date))$")


def _snake(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", name).lower()


def _sql_files(ctx):
    for rel in ctx.schema:
        if rel.endswith(".sql"):
            yield rel, ctx.text(rel)
    for s in ctx.sources(("go", "typescript", "python")):       # migrations written in code (strings)
        pass


def _defaults(ctx) -> dict:
    out: dict = {}
    for rel, text in _sql_files(ctx):
        for m in CREATE_TABLE.finditer(text):
            depth, i = 1, m.end()
            while i < len(text) and depth:
                depth += {"(": 1, ")": -1}.get(text[i], 0)
                i += 1
            for c in COL_DEFAULT.finditer(text[m.end():i]):
                out[(m.group(1).lower(), c.group(1).lower())] = c.group(2)
        for m in ALTER_DEFAULT.finditer(text):
            out[(m.group(1).lower(), m.group(2).lower())] = m.group(3)
    return out


def find_zero(ctx) -> list[dict]:
    defaults = {k: v for k, v in _defaults(ctx).items() if v.lower() not in ZERO}
    if not defaults:
        return []
    out = []
    creates = any(re.search(r"\.Create\(", s.nocom) for s in ctx.sources(("go",)))
    if not creates:
        return []
    for s in ctx.sources(("go",)):
        for sm in GO_STRUCT.finditer(s.nocom):
            name = sm.group(1)
            tm = re.search(rf"func\s+\(\w*\s*\*?{name}\)\s+TableName\(\)\s+string\s*\{{\s*return\s+\"(\w+)\"", s.nocom)
            tables = [tm.group(1)] if tm else [_snake(name), _snake(name) + "s", _snake(name) + "es", re.sub(r"y$", "ies", _snake(name))]
            end = s.nocom.find("\n}", sm.end())
            for fm in GO_FIELD.finditer(s.nocom[sm.end():end]):
                field, ptr, typ, tag = fm.group(1), fm.group(2), fm.group(3), fm.group(4) or ""
                if ptr or "default:" in tag or typ.startswith(("sql.Null", "gorm.", "[]", "map")):
                    continue
                cm = re.search(r"column:(\w+)", tag)
                col = cm.group(1) if cm else _snake(field)
                hit = next(((t, defaults[(t, col)]) for t in tables if (t, col) in defaults), None)
                if hit:
                    n = s.line_of(sm.end() + fm.start(1))
                    out.append(place("zero_default", s, n, [f"{name}.{field} ({typ}) maps to {hit[0]}.{col} DEFAULT {hit[1]}; "
                                                            "no default tag, not a pointer"]))
    return out


UNIQUE_INLINE = re.compile(r"^\s*[\"`]?(\w+)[\"`]?\s+[^,\n]*\bUNIQUE\b", re.I | re.M)
UNIQUE_CONS = re.compile(r"\bUNIQUE\s*\(([^)]*)\)", re.I)
UNIQUE_INDEX = re.compile(r"CREATE\s+UNIQUE\s+INDEX[^;]*?\bON\s+[\"`]?(?:\w+\.)?(\w+)[\"`]?\s*(?:USING\s+\w+\s*)?\(([^)]*)\)([^;]*);", re.I | re.S)


def find_soft(ctx) -> list[dict]:
    out = []
    soft_tables = set()
    for rel, text in _sql_files(ctx):
        for m in CREATE_TABLE.finditer(text):
            depth, i = 1, m.end()
            while i < len(text) and depth:
                depth += {"(": 1, ")": -1}.get(text[i], 0)
                i += 1
            body = text[m.end():i]
            if SOFT.search(body):
                soft_tables.add(m.group(1).lower())
        for m in re.finditer(r"ALTER\s+TABLE\s+[\"`]?(?:\w+\.)?(\w+)[\"`]?[^;]*?\bADD\s+(?:COLUMN\s+)?[\"`]?(?:deleted_?at|is_?deleted|archived_?at)", text, re.I):
            soft_tables.add(m.group(1).lower())
    for rel, text in _sql_files(ctx):
        s = Src(rel, text, "sql")
        for m in CREATE_TABLE.finditer(text):
            t = m.group(1).lower()
            if t not in soft_tables:
                continue
            depth, i = 1, m.end()
            while i < len(text) and depth:
                depth += {"(": 1, ")": -1}.get(text[i], 0)
                i += 1
            body = text[m.end():i]
            for u in list(UNIQUE_INLINE.finditer(body)) + list(UNIQUE_CONS.finditer(body)):
                if re.match(r"(?i)\s*(?:id|uuid)\s", u.group(0)) or "PRIMARY" in u.group(0).upper():
                    continue
                n = s.line_of(m.end() + u.start())
                out.append(place("soft_delete_unique", s, n, [f"table {t} has a soft-delete column; unique key not limited to live rows: "
                                                              f"{u.group(0).strip()[:120]}"], function=t))
        for m in UNIQUE_INDEX.finditer(text):
            if m.group(1).lower() in soft_tables and not re.search(r"\bWHERE\b", m.group(3), re.I):
                out.append(place("soft_delete_unique", s, s.line_of(m.start()), [f"unique index on {m.group(1)}({m.group(2)}) without a "
                                                                                 "WHERE on the soft-delete column"], function=m.group(1)))
    # migrations written in Python (Alembic op.create_table)
    for rel in ctx.all_files:
        if not rel.endswith(".py") or not re.search(r"(?i)(alembic|migrations?)/", rel):
            continue
        text = ctx.text(rel)
        s = Src(rel, text, "python")
        for m in re.finditer(r"op\.create_table\(\s*['\"](\w+)['\"](.*?)\n\s*\)\s*\n", text, re.S):
            if not SOFT.search(m.group(2)):
                continue
            for u in re.finditer(r"UniqueConstraint\(([^)]*)\)|sa\.Column\(\s*['\"](\w+)['\"][^\n]*unique=True", m.group(2)):
                if "postgresql_where" in u.group(0) or (u.group(2) or "") in ("id",):
                    continue
                n = s.line_of(m.start(2) + u.start())
                out.append(place("soft_delete_unique", s, n, [f"table {m.group(1)} has a soft-delete column; unique key not limited to "
                                                              f"live rows: {u.group(0).strip()[:120]}"], function=m.group(1)))
    # Prisma and model classes
    for rel in ctx.schema:
        if not rel.endswith(".prisma"):
            continue
        text = ctx.text(rel)
        s = Src(rel, text, "prisma")
        for m in re.finditer(r"^model\s+(\w+)\s*\{(.*?)^\}", text, re.M | re.S):
            if not SOFT.search(m.group(2)):
                continue
            for u in re.finditer(r"@unique\b|@@unique\(", m.group(2)):
                n = s.line_of(m.start(2) + u.start())
                if re.match(r"\s*id\s", s.line(n)):
                    continue
                out.append(place("soft_delete_unique", s, n, [f"model {m.group(1)} has a soft-delete field; unique key: {s.line(n).strip()[:120]}"],
                                 function=m.group(1)))
    for s in ctx.sources(("python", "go", "typescript")):
        if not SOFT.search(s.nocom):
            continue
        for n, m in s.finditer(re.compile(r"unique\s*=\s*True|UniqueConstraint\((?![^)]*condition)|uniqueIndex|@Unique\(|unique:\s*true|"
                                          r"@Index\([^)]*unique:\s*true")):
            f = s.func_at(n)
            cls = re.findall(r"^\s*(?:class|type|model|export\s+class)\s+(\w+)", s.span(max(1, n - 60), n), re.M)
            region = s.span(max(1, n - 60), n + 60)
            if SOFT.search(region) and not re.search(r"(?i)where|condition|partial|filter", s.line(n)):
                out.append(place("soft_delete_unique", s, n, [f"model {cls[-1] if cls else ''} has a soft-delete field near a unique key: "
                                                              f"{s.line(n).strip()[:120]}"], function=cls[-1] if cls else (f["name"] if f else "")))
    return out


GO_CFG = re.compile(r"^type\s+(\w*(?:Config|Settings|Options|Conf|Env)\w*)\s+struct\s*\{", re.M)
PY_SETTINGS = re.compile(r"^class\s+(\w+)\((?:[\w.]*BaseSettings|BaseConfig|Settings)\)\s*:", re.M)
TS_ENV = re.compile(r"^\s*(\w+)\s*:\s*(?:Number\(|parseInt\(|parseFloat\(|z\.|Joi\.|env\.|process\.env)", re.M)


def find_config(ctx) -> list[dict]:
    from collections import Counter
    srcs = list(ctx.sources())
    # every `.name` read and every quoted 'name' in the server files, counted once (a search per field is quadratic)
    member = Counter(m for s in srcs for m in re.findall(r"\.([A-Za-z_]\w*)\b", s.nocom))
    quoted = Counter(m for s in srcs for m in re.findall(r"['\"]([A-Za-z_]\w*)['\"]", s.nocom))
    out = []
    for s in ctx.sources(("go",)):
        for sm in GO_CFG.finditer(s.nocom):
            end = s.nocom.find("\n}", sm.end())
            own = Counter(re.findall(r"\.([A-Za-z_]\w*)\b", s.nocom[sm.start():end]))
            for fm in GO_FIELD.finditer(s.nocom[sm.end():end]):
                f = fm.group(1)
                if LIMIT_WORD.search(f) and member[f] - own[f] <= 0:
                    n = s.line_of(sm.end() + fm.start(1))
                    out.append(place("config_unused", s, n, [f"setting {sm.group(1)}.{f} loaded; no code reads .{f}"]))
    for s in ctx.sources(("python",)):
        for cm in PY_SETTINGS.finditer(s.nocom):
            for fm in re.finditer(r"^\s{4}([a-zA-Z_]\w*)\s*:\s*[\w\[\], |.]+(?:=|$)", s.nocom[cm.end():cm.end() + 8000], re.M):
                f = fm.group(1)
                if LIMIT_WORD.search(f) and not member[f] and not quoted[f]:
                    n = s.line_of(cm.end() + fm.start(1))
                    out.append(place("config_unused", s, n, [f"setting {cm.group(1)}.{f} loaded; no code reads .{f}"]))
    for s in ctx.sources(("typescript",)):
        if not re.search(r"process\.env|z\.object|Joi\.object", s.nocom) or not re.search(r"(?i)config|env|settings", s.rel):
            continue
        own_m = Counter(re.findall(r"\.([A-Za-z_]\w*)\b", s.nocom))
        own_q = Counter(re.findall(r"['\"]([A-Za-z_]\w*)['\"]", s.nocom))
        for n, m in s.finditer(TS_ENV):
            f = m.group(1)
            if LIMIT_WORD.search(f) and member[f] - own_m[f] <= 0 and quoted[f] - own_q[f] <= 0:
                out.append(place("config_unused", s, n, [f"setting {f} loaded; no code outside its file reads it"]))
    corpus_lines = [ln for s in srcs for ln in s.nocom.splitlines()]
    # deadline-like columns written, never compared
    for rel in ctx.schema:
        if not rel.endswith(".prisma"):
            continue
        text = ctx.text(rel)
        s = Src(rel, text, "prisma")
        for n, ln in enumerate(s.lines, 1):
            fm = re.match(r"^\s+(\w+)\s+DateTime\b", ln)
            if not fm or not DEADLINE.match(fm.group(1)):
                continue
            f = fm.group(1)
            hits = [ln for ln in corpus_lines if f in ln and re.search(rf"\b{f}\b", ln)]
            compared = [h for h in hits if re.search(rf"\b{f}\b\s*:\s*\{{\s*(?:lt|lte|gt|gte|not)\b|\.{f}\b\s*[<>]|[<>]=?\s*\w*\.{f}\b|\.{f}\b[^\n]*\.(?:getTime|isBefore|isAfter)\(|"
                                                     rf"(?:isBefore|isAfter|compare\w*|differenceIn\w*)\([^)]*\b{f}\b|orderBy[^\n]*\b{f}\b", h)]
            if hits and not compared:
                out.append(place("config_unused", s, n, [f"deadline column {f}: written or read in {len(hits)} line(s), never compared with a time"],
                                 function=f))
    return out
