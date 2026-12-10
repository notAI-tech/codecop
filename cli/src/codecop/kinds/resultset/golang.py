"""Go reads that bring every row into the process (text; braces.py).

  gorm   `.Find(&rows)` (not into a value the function declares as one struct)
  sqlx   `.Select(&rows, query, ...)` / `.SelectContext(ctx, &rows, query, ...)`
  pgx    `rows, err := pgx.CollectRows(...)`
  rows   `for rows.Next() { ...; list = append(list, item) }`: database/sql, pgx or sqlx rows read into a slice
  ent    `.All(ctx)` on a chain that has `.Query()`
  bun    `.Scan(ctx, &rows)` on a `NewSelect()` chain, into a slice the function declares
  pop    `.All(&rows)`

Bounded: `.Limit(` / `.Offset(` / `.Paginate(` on the chain or on the builder's variable earlier in the function, `LIMIT` in
the statement's text (the query variable is followed to its assignment).
"""

from __future__ import annotations

import re
from pathlib import Path

from . import braces as B

LANG = B.Lang(
    name="go",
    functions=[(re.compile(r"\bfunc\b\s*(?:\([^()]*\)\s*)?(\w+)\s*[(\[]"), 1), (re.compile(r"\bfunc\b"), 0)],
    not_functions=None,
    bind=re.compile(r"(?:^|[\n;{}])\s*(?:var\s+)?(\w+(?:\s*,\s*\w+)*)\s*:?=\s*$"),
    passes=re.compile(r"\s*\.Error\b"),
    bounded=re.compile(r"\.Limit\(|\bLIMIT\b|\.Offset\(|\.First\(|\.Take\(|\.Paginate\(|\bFETCH\s+FIRST\b|\.FindInBatches\(", re.I),
    count=(re.compile(r"\blen\(\s*$"), re.compile(r"\s*\)")),
    test=[(None, re.compile(r"\s*[=!]=\s*nil\b")), (re.compile(r"\blen\(\s*$"), re.compile(r"\s*\)\s*(?:[=!]=|[<>]=?)\s*[01]\b"))],
    first=re.compile(r"\s*\[\s*0\s*\]"),
    slice=re.compile(r"\s*\[\s*0?\s*:\s*(\d+)\s*\]"),
    filter=re.compile(r"(?!)"),
    loop_before=re.compile(r"\brange\s+$"),
    loop_after=re.compile(r"(?!)"),
    returned=[(re.compile(r"\breturn\s+(?:[^;\n]*,\s*)?&?$"), re.compile(r"\s*(?:,|\n|$|\})"))],
    export=re.compile(r"\.(?:JSON|IndentedJSON|PureJSON|XML|YAML|Render|Encode|Marshal|MarshalIndent|HTML|Send|Respond\w*|Write\w*)\s*\(\s*"
                      r"(?:[^(){};]*,\s*)?(?:[\w.\[\]]+\{[^{}]*)?&?$"),
    statement_end="\n",
    in_place=(re.compile(r"(?:^|\n)\s*(?:if\s+)?(?:(?:err|_)\s*:?=\s*)?[\w.]+\(\s*(?:[^;{}\n()]*,\s*)?$"),
              re.compile(r"\s*(?:,[^;{}\n()]*)?\)\s*(?:;\s*err\s*!=\s*nil\s*\{|\n|$)")),
)

TRIGGER = re.compile(r"\.Find\(|\.Select(?:Context)?\(|CollectRows\(|\.Next\(\)|\.All\(|\.Scan\(")
SKIP = re.compile(r"(^|/)vendor/|\.pb\.go$|_gen\.go$")
T_FIND = re.compile(r"\.Find\s*\(")
T_SELECT = re.compile(r"\.Select(?:Context)?\s*\(")
T_COLLECT = re.compile(r"\bpgx\.CollectRows\s*\(")
T_NEXT = re.compile(r"\bfor\s+(\w+)\.Next\(\)\s*\{")
T_ALL = re.compile(r"\.All\s*\(")
T_SCAN = re.compile(r"\.Scan\s*\(")
DEST = re.compile(r"\s*(?:\w+\s*,\s*)?&([\w.]+)\s*(?:,|$)")


def fetches(f: B.File):
    code = f.code
    for m in T_FIND.finditer(code):
        d = DEST.match(B.args_of(f, m)[0])
        _, recv = B.chain(f, m)
        if not d or "NewSelect()" in recv or B.declared_slice(f, d.group(1), m.start()) is False:
            continue
        yield {"pos": m.start(), "end": B.call_end(f, m), "shape": "gorm", "dest": d.group(1)}
    for m in T_SELECT.finditer(code):
        arg = B.args_of(f, m)[0]
        d = DEST.match(arg)
        if d and "," in arg:
            yield {"pos": m.start(), "end": B.call_end(f, m), "shape": "sqlx", "dest": d.group(1)}
    for m in T_COLLECT.finditer(code):
        yield {"pos": m.start(), "start": m.start(), "end": B.call_end(f, m), "shape": "pgx"}
    for m in T_NEXT.finditer(code):
        close = f.pairs.get(m.end() - 1)
        if close is None:
            continue
        fn = f.function(m.start())
        rest = code[close:fn[3]] if fn else ""
        # the slice the loop fills: appended to itself in the loop and named again after it (not a row's scan targets)
        a = next((x for x in re.finditer(r"([\w.]+)\s*=\s*append\(\s*([\w.]+)\s*,", code[m.end():close])
                  if x.group(1) == x.group(2) and re.search(rf"(?<![\w.]){re.escape(x.group(1))}(?!\w)", rest)), None)
        if a:
            yield {"pos": m.start(), "start": m.start(), "end": close + 1, "shape": "rows", "dest": a.group(1), "names": [m.group(1)]}
    for m in T_ALL.finditer(code):
        arg = B.args_of(f, m)[0].strip()
        _, recv = B.chain(f, m)
        if arg.startswith("&"):
            yield {"pos": m.start(), "end": B.call_end(f, m), "shape": "pop", "dest": DEST.match(arg).group(1) if DEST.match(arg) else ""}
        elif re.search(r"\.Query\w*\(\)", recv) and arg and "," not in arg:
            yield {"pos": m.start(), "end": B.call_end(f, m), "shape": "ent"}
    for m in T_SCAN.finditer(code):
        d = DEST.match(B.args_of(f, m)[0])
        s, recv = B.chain(f, m)
        if not d:
            continue
        fn = f.function(m.start())
        more = f.expand(set(re.findall(r"[A-Za-z_]\w*", recv)), fn[2] if fn else 0, s)
        if ("NewSelect()" in recv or "NewSelect()" in more) and B.declared_slice(f, d.group(1), m.start()):
            yield {"pos": m.start(), "end": B.call_end(f, m), "shape": "bun", "dest": d.group(1)}


def sites(root: Path, files: list[str]) -> list[dict]:
    return B.sites(root, files, LANG, TRIGGER, fetches, skip=SKIP)
