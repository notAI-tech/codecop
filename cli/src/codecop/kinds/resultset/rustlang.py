"""Rust reads that bring every row into the process (text; braces.py).

  sqlx    `.fetch_all(` (a `.fetch(` stream is not a site)
  diesel  `.load(` / `.load::<T>(` / `.get_results(` in a file that names diesel
  seaorm  `.all(db)` on a `find` chain in a file that names sea_orm
  rusqlite  `.collect(` of a `query_map` / `query_and_then` (on the chain, or on the rows a `let` above bound)

Bounded: `LIMIT` in the statement's text, `.limit(` / `.paginate(` on the chain.
"""

from __future__ import annotations

import re
from pathlib import Path

from . import braces as B

LANG = B.Lang(
    name="rust",
    functions=[(re.compile(r"\bfn\s+(\w+)"), 1)],
    not_functions=None,
    bind=re.compile(r"\blet\s+(?:mut\s+)?(\w+)\s*(?::\s*(?P<type>[^=;]+?))?\s*=\s*$"),
    passes=re.compile(r"\s*(?:\.\s*await\b|\?|\.\s*(?:unwrap|expect|map_err|context|with_\w+|unwrap_or_default|into)\b)"),
    bounded=re.compile(r"\bLIMIT\b|\.limit\(|\.paginate\(|\.first\(|\.one\(|\bFETCH\s+FIRST\b", re.I),
    count=(None, re.compile(r"\s*\.len\(\)")),
    test=[(None, re.compile(r"\s*\.is_empty\(\)"))],
    first=re.compile(r"\s*(?:\[\s*0\s*\]|\.(?:first\(\)|get\(\s*0\s*\)|pop\(\)|(?:into_iter|iter)\(\)\s*\.next\(\)))"),
    slice=re.compile(r"\s*(?:\[\s*\.\.\s*(\d+)\s*\]|\.(?:into_iter|iter)\(\)\s*\.take\(\s*(?=\d)(\d+)\s*\)|\.truncate\(\s*(?=\d)(\d+)\s*\))"),
    filter=re.compile(r"\s*\.(?:into_iter|iter)\(\)\s*\.(?:filter|find|any|all|position|filter_map|take_while|skip_while|find_map)\s*\("),
    loop_before=re.compile(r"\bfor\s+[^{};]*?\s+in\s+&?(?:mut\s+)?$"),
    loop_after=re.compile(r"\s*\.(?:into_iter|iter)\(\)\s*\.for_each\s*\("),
    returned=[(re.compile(r"(?:\breturn\s+|\bOk\(\s*|\bSome\(\s*)$"), re.compile(r"\s*(?:\)|;|\n|\}|$)")),
              (re.compile(r"(?:^|[;{}\n])\s*$"), re.compile(r"\s*\}"))],
    export=re.compile(r"(?:\bJson|\.json|\bto_string|\bto_vec|\bto_value|\bto_string_pretty)\s*\(\s*&?(?:[\w:]+\s*\{[^{}]*)?$"),
    iter_skip=re.compile(r"\s*\.(?:into_iter|iter|iter_mut)\(\)"),
    foreach_returns=True,
)

TRIGGER = re.compile(r"\.fetch_all\(|\.load(?:::<[^()]*>)?\(|\.get_results(?:::<[^()]*>)?\(|\.all\(|\.query_map\(|\.query_and_then\(")
SKIP = re.compile(r"(^|/)target/")
T_FETCH_ALL = re.compile(r"\.fetch_all\s*\(")
T_LOAD = re.compile(r"\.(?:load|get_results)\s*(?:::\s*<[^()]*>)?\s*\(")
T_ALL = re.compile(r"\.all\s*\(")
T_COLLECT = re.compile(r"\.collect\s*(?:::\s*<[^()]*>)?\s*\(")
ROWS_OF = re.compile(r"\.query_(?:map|and_then)\s*\(")


def fetches(f: B.File):
    code = f.code
    for m in T_FETCH_ALL.finditer(code):
        yield {"pos": m.start(), "end": B.call_end(f, m), "shape": "sqlx"}
    if "diesel" in f.src:
        for m in T_LOAD.finditer(code):
            if B.args_of(f, m)[0].strip() and not re.search(r"\b(?:update|insert_into|delete|replace_into)\s*\(", B.chain(f, m)[1]):
                yield {"pos": m.start(), "end": B.call_end(f, m), "shape": "diesel"}
    if "rusqlite" in f.src:
        for m in T_COLLECT.finditer(code):
            start, recv = B.chain(f, m)
            name = re.fullmatch(r"\s*(\w+)\s*", recv)
            lets = list(re.finditer(rf"\blet\s+(?:mut\s+)?{name.group(1)}\s*(?::[^=;]+)?=", code[max(0, start - 2000):start])) if name else []
            bound = code[max(0, start - 2000):start][lets[-1].end():].split(";", 1)[0] if lets else ""
            if ROWS_OF.search(recv) or ROWS_OF.search(bound):
                yield {"pos": m.start(), "end": B.call_end(f, m), "shape": "rusqlite"}
    if "sea_orm" in f.src:
        for m in T_ALL.finditer(code):
            arg = B.args_of(f, m)[0].strip()
            _, recv = B.chain(f, m)
            if arg and "|" not in arg and re.search(r"\bfind\w*\s*\(", recv):
                yield {"pos": m.start(), "end": B.call_end(f, m), "shape": "seaorm"}


def sites(root: Path, files: list[str]) -> list[dict]:
    return B.sites(root, files, LANG, TRIGGER, fetches, skip=SKIP)
