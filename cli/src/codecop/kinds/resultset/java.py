"""Java reads that bring every row into the process (text; braces.py).

  jpa          `.getResultList()`
  spring-data  `.findAll(...)` with no Pageable; a derived finder (`.findBy...(`, `.findAllBy...(`) only on a receiver named
               like a repository (`...Repository`, `...Repo`, `...Dao`, a plural) and where its result is declared a List /
               Collection / Iterable / Set, or looped directly
  jooq         `.fetch()` / `.fetchInto(` / `.fetchMaps()` / `.fetchSet(` / `.fetchArray()` on a select chain
  mybatis      `.selectList(`; a call on a `...Mapper` whose result is declared a List
  jdbc         `jdbcTemplate.query(` / `.queryForList(`; `while (rs.next()) { list.add(...) }`

Bounded: a Pageable / PageRequest / RowBounds argument, `PageHelper.startPage(` before a mapper call, `setMaxResults`, `.limit(`, `LIMIT` in the text.
"""

from __future__ import annotations

import re
from pathlib import Path

from . import braces as B

_ARGS = r"\([^()]*(?:\([^()]*\)[^()]*)*\)"
LISTY = re.compile(r"\b(?:List|Collection|Iterable|Set|ArrayList|Stream)\s*<|\[\]$")
LANG = B.Lang(
    name="java",
    functions=[(re.compile(r"[\w>\]]\s+(\w+)\s*" + _ARGS + r"\s*(?:throws\s+[\w.,\s]+)?$"), 1)],
    not_functions=re.compile(r"\bnew\s+[\w.<>]+\s*\([^{}]*$|->\s*$|^(?:\}?\s*(?:else\s+)?(?:if|for|while|switch|catch|synchronized|try)\b)|^(?:do|try|else|finally|static)$"),
    bind=re.compile(r"(?:(?:^|[\n;{}(])\s*(?:final\s+)?(?P<type>[\w.]+(?:\s*<[^=;]*>)?(?:\[\])?)\s+)?(?<![\w.])(?P<v>\w+)\s*=\s*$"),
    passes=re.compile(r"(?!)"),
    bounded=re.compile(r"setMaxResults|\.limit\(|\bLIMIT\b|Pageable|PageRequest|\bpageable\b|RowBounds|fetchOne|fetchAny|\bFETCH\s+FIRST\b|"
                       r"\.findFirst\w*\(|\.findTop\w*\(|\.setFetchSize\(", re.I),
    count=(None, re.compile(r"\s*\.size\(\)")),
    test=[(None, re.compile(r"\s*\.isEmpty\(\)")), (None, re.compile(r"\s*[=!]=\s*null\b"))],
    first=re.compile(r"\s*\.(?:get\(\s*0\s*\)|getFirst\(\)|iterator\(\)\.next\(\)|stream\(\)\.findFirst\(\))"),
    slice=re.compile(r"\s*\.(?:subList\(\s*0\s*,\s*(\d+)\s*\)|stream\(\)\.limit\(\s*(?=\d)(\d+)\s*\))"),
    filter=re.compile(r"\s*\.stream\(\)\s*\.(?:filter|anyMatch|noneMatch|allMatch|takeWhile|dropWhile)\s*\("),
    loop_before=re.compile(r"\bfor\s*\(\s*[^():;]*:\s*$"),
    loop_after=re.compile(r"\s*\.forEach\s*\("),
    returned=[(re.compile(r"\breturn\s+$"), re.compile(r"\s*;"))],
    export=re.compile(r"(?:\bResponseEntity(?:\s*\.\s*\w+)?|\.writeValueAsString|\.writeValue|\.toJson|\.addAttribute|\.addObject|\.body|\.ok|"
                      r"\.entity)\s*\(\s*(?:[^(){};]*,\s*)?$"),
)

TRIGGER = re.compile(r"getResultList\(|\.find(?:All|By)\w*\(|\.fetch\w*\(|\.selectList\(|Mapper\.\w+\(|\.query(?:ForList)?\(|\.next\(\)")
SKIP = re.compile(r"(^|/)(target|build|generated)/")
T_RESULT = re.compile(r"\.getResultList\s*\(")
T_SPRING = re.compile(r"\.(findAll\w*|findBy\w+)\s*\(")
T_JOOQ = re.compile(r"\.(?:fetch|fetchInto|fetchMaps|fetchSet|fetchArray)\s*\(")
T_SELECT_LIST = re.compile(r"\.selectList\s*\(")
T_MAPPER = re.compile(r"(?<![\w.])(?:this\s*\.\s*)?\w*[mM]apper\s*\.\s*(?!selectOne|selectById|insert|update|delete|count)\w+\s*\(")
T_TEMPLATE = re.compile(r"\.(?:queryForList|query)\s*\(")
T_NEXT = re.compile(r"\bwhile\s*\(\s*(\w+)\.next\(\)\s*\)\s*\{")
PAGED = re.compile(r"(?i)pageable|pagerequest|\bpage\b|\blimit\b")


def fetches(f: B.File):
    code = f.code
    for m in T_RESULT.finditer(code):
        yield {"pos": m.start(), "end": B.call_end(f, m), "shape": "jpa"}
    for m in T_SPRING.finditer(code):
        arg = B.args_of(f, m)[0]
        _, recv = B.chain(f, m)
        if not recv.strip() or ".stream()" in recv:
            continue
        fx = {"pos": m.start(), "end": B.call_end(f, m), "shape": "spring-data", "bounded": bool(PAGED.search(arg))}
        if m.group(1) != "findAll":         # a derived finder: on a repository, its result declared a list
            if not re.search(r"(?i)(?:repo|repository|dao|s)$", recv.strip()):
                continue
            fx["need_type"] = LISTY
        yield fx
    for m in T_JOOQ.finditer(code):
        s, recv = B.chain(f, m)
        fn = f.function(m.start())
        more = f.expand(set(re.findall(r"[A-Za-z_]\w*", recv)), fn[2] if fn else 0, s)
        if re.search(r"\.select\w*\s*\(|\.from\s*\(", recv + more):
            yield {"pos": m.start(), "end": B.call_end(f, m), "shape": "jooq"}
    for m in T_SELECT_LIST.finditer(code):
        if not re.search(r"(?i)(?:session|template|dao)\w*$", B.chain(f, m)[1].strip()):
            continue
        yield {"pos": m.start(), "end": B.call_end(f, m), "shape": "mybatis", "bounded": "RowBounds" in B.args_of(f, m)[0]}
    for m in T_MAPPER.finditer(code):
        fn = f.function(m.start())          # PageHelper.startPage(..) before a mapper call pages it
        yield {"pos": m.start(), "start": m.start(), "end": B.call_end(f, m), "shape": "mybatis", "need_type": LISTY,
               "bounded": bool(fn and "PageHelper.startPage(" in code[fn[2]:m.start()])}
    for m in T_TEMPLATE.finditer(code):
        _, recv = B.chain(f, m)
        if re.search(r"(?i)jdbc|template\w*$", recv.strip()):
            yield {"pos": m.start(), "end": B.call_end(f, m), "shape": "jdbc"}
    for m in T_NEXT.finditer(code):
        close = f.pairs.get(m.end() - 1)
        a = re.search(r"(?<![\w.])(\w+)\.add\s*\(", code[m.end():close]) if close else None
        if a:
            yield {"pos": m.start(), "start": m.start(), "end": close + 1, "shape": "jdbc", "dest": a.group(1), "names": [m.group(1)]}


def sites(root: Path, files: list[str]) -> list[dict]:
    return B.sites(root, files, LANG, TRIGGER, fetches, skip=SKIP)
