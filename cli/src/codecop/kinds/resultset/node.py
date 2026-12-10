"""Node / TypeScript reads that bring every row into the process (text; braces.py). Prisma `findMany` stays in extract.py.

  typeorm    `.getMany()` / `.getRawMany()` on a query builder; `.find(` / `.findBy(` on a repository, a manager or an entity
             class, with no argument or an options object (never a callback: that is an array's find)
  sequelize  `Model.findAll(` with no argument or an options object
  kysely     `.execute()` on a chain that has `.selectFrom(`
  drizzle    an awaited or returned `.select(..).from(..)` chain
  knex       an awaited or returned `knex('table')...` / `.select(..).from('table')` chain
  pg         an awaited `.query(` on a pool / client / connection whose text is a SELECT: `res.rows`, `{ rows }`, `[rows]`
  postgres   an awaited sql`select ...` tagged template

Bounded (not a site's finding): `take:` / `limit:` in the options, `.limit(` / `.take(` / `.first(` / `.offset(` on the chain or
on the builder's variable earlier in the function, `LIMIT` in the text.
"""

from __future__ import annotations

import re
from pathlib import Path

from . import braces as B

_ARGS = r"\([^()]*(?:\([^()]*\)[^()]*)*\)"
LANG = B.Lang(
    name="typescript",
    functions=[(re.compile(r"\bfunction\b\s*\*?\s*([\w$]*)"), 1),
               (re.compile(r"(?:(?:const|let|var)\s+([\w$]+)\s*(?::[^=]+)?=\s*)?(?:async\s*)?(?:" + _ARGS + r"|[\w$]+)\s*(?::\s*[^=;{}]+)?=>\s*$"), 1),
               (re.compile(r"(?:^|\s)(?:(?:async|static|public|private|protected|override|get|set)\s+)*\*?\s*([\w$]+)\s*(?:<[^<>]*>)?\s*"
                           + _ARGS + r"\s*(?::\s*[^;{}]+)?$"), 1)],
    not_functions=re.compile(r"^(?:\}?\s*(?:else\s+)?(?:if|for|while|switch|catch|with)\b|do$|try$|else$|finally$)"),
    bind=re.compile(r"(?:(?:const|let|var)\s+|(?<![\w$.]))(\[[^\]=]*\]|\{[^{}=]*\}|[\w$]+)\s*(?::\s*(?P<type>[^=;]+?))?\s*=\s*(?:await\s+)?\(?\s*$"),
    passes=re.compile(r"\s*(?:!(?!=)|as\s+[\w$<>\[\]., |]+)"),
    bounded=re.compile(r"\.limit\(|\.take\(|\btake\s*:|\blimit\s*:|\bLIMIT\b|\.first\(|\.findOne|\.getOne|\.paginate\(|\.offset\(|\.skip\(|"
                       r"\bFETCH\s+FIRST\b|\.top\(|\.executeTakeFirst|\.getCount\(\)\s*$", re.I),
    count=(None, re.compile(r"\s*(?:\?\.|\.)\s*length\b(?!\s*=[^=])")),
    test=[(re.compile(r"(?:!|\b(?:if|while)\s*\(|&&|\|\||isArray\()\s*$"), re.compile(r"\s*(?:[)&|?]|$)")),
          (None, re.compile(r"\s*[=!]==?\s*(?:null|undefined)\b")), (None, re.compile(r"\s*(?:&&|\|\|)"))],
    first=re.compile(r"\s*(?:\[\s*0\s*\]|(?:\?\.|\.)at\(\s*0\s*\)|(?:\?\.|\.)shift\(\))"),
    slice=re.compile(r"\s*\.slice\(\s*0\s*,\s*(\d+)\s*\)"),
    filter=re.compile(r"\s*(?:\?\.|\.)(?:filter|find|findIndex|some|every)\s*\("),
    loop_before=re.compile(r"\bfor\s*(?:await\s*)?\(\s*(?:const|let|var)\s+[^()]*?\s+of\s+(?:await\s+)?$"),
    loop_after=re.compile(r"\s*(?:\?\.|\.)forEach\s*\("),
    returned=[(re.compile(r"\breturn\s+(?:await\s+)?$"), re.compile(r"\s*(?:;|\n|\}|$|\.map\()")),
              (re.compile(r"\breturn\s*\{[^{}]*$"), re.compile(r"\s*[,}]")),
              (re.compile(r"=>\s*(?:await\s+)?$"), re.compile(r"\s*(?:;|\n|\)|,|$)"))],
    export=re.compile(r"(?:\.json|\.send|\.render|\bJSON\.stringify|\.end|\.write)\s*\(\s*(?:[^(){};]*,\s*)?(?:\{[^{}]*)?(?:await\s+)?$"),
)

TRIGGER = re.compile(r"\.getMany\(|\.getRawMany\(|\.find(?:By)?\(|\.findAll\(|\.execute\(|\.from\(|\.query\(|\bsql\s*(?:<[^`\n]*>)?`|knex|\btrx\(|\bdb\(")
SKIP = re.compile(r"\.d\.ts$|\.min\.|(^|/)(node_modules|dist|build)/")
T_BUILDER = re.compile(r"\.(getMany|getRawMany)\s*\(")
T_FIND = re.compile(r"\.(find|findBy)\s*\(")
T_FINDALL = re.compile(r"\.findAll\s*\(")
T_EXECUTE = re.compile(r"\.execute\s*\(")
T_FROM = re.compile(r"\.from\s*\(")
T_KNEX = re.compile(r"(?<![\w$.])((?:[\w$]*[kK]nex)|db|trx|database)\s*\(\s*['\"`]\s*['\"`]\s*\)")
T_QUERY = re.compile(r"\.query\s*\(")
T_SQL = re.compile(r"(?<![\w$.])sql\s*(?:<[^`\n]*>)?`")
REPO = re.compile(r"(?i)(?:repo|repository|manager)\w*$|getRepository\(|getManager\(|getTreeRepository\(|getMongoRepository\(|^[A-Z][\w$]*$")
NOT_ENTITY = {"Array", "Object", "Promise", "JSON", "Math", "Set", "Map", "String", "Number", "Reflect", "Symbol"}
MODEL = re.compile(r"(?:^|\.)[A-Z][\w$]*$|[mM]odel$")
DRIVER = re.compile(r"(?i)^(?:pool|client|db|conn|connection|pg|tx|trx|database|sql)\w*$")
WRITES = re.compile(r"\.(?:insert|update|del|delete|into|returning|onConflict|merge|truncate|increment|decrement)\s*\(")
EXECUTED = re.compile(r"(?:\bawait\s+|\breturn\s+(?:await\s+)?|=>\s*(?:await\s+)?)$")


def _last(text: str) -> str:
    m = re.search(r"([\w$]+)\s*(?:\?|!)?$", text.rstrip())
    return m.group(1) if m else ""


def fetches(f: B.File):
    code = f.code
    orm_file = re.search(r"typeorm|sequelize", f.src) is not None
    for m in T_BUILDER.finditer(code):
        yield {"pos": m.start(), "end": B.call_end(f, m), "shape": "typeorm"}
    for m in T_FIND.finditer(code):
        arg = B.args_of(f, m)[0].strip()
        _, recv = B.chain(f, m)
        root = recv.strip()
        manager = re.search(r"(?i)manager\w*$|getManager\(\)$", root) is not None
        if not (arg == "" or arg.startswith("{") or (manager and re.match(r"[A-Z][\w$]*\s*(?:,\s*\{|$)", arg))):
            continue
        if not REPO.search(root) or root in NOT_ENTITY or (re.fullmatch(r"[A-Z][\w$]*", root) and not orm_file):
            continue
        yield {"pos": m.start(), "end": B.call_end(f, m), "shape": "typeorm"}
    for m in T_FINDALL.finditer(code):
        arg = B.args_of(f, m)[0].strip()
        _, recv = B.chain(f, m)
        if (arg == "" or arg.startswith("{")) and MODEL.search(recv.strip()):
            yield {"pos": m.start(), "end": B.call_end(f, m), "shape": "sequelize"}
    for m in T_EXECUTE.finditer(code):
        s, recv = B.chain(f, m)
        fn = f.function(m.start())
        more = f.expand(set(re.findall(r"[A-Za-z_$][\w$]*", recv)), fn[2] if fn else 0, s)
        if ".selectFrom(" in recv or ".selectFrom(" in more:
            yield {"pos": m.start(), "end": B.call_end(f, m), "shape": "kysely"}
    done = set()
    for rx in (T_FROM, T_KNEX):
        for m in rx.finditer(code):
            if rx is T_FROM:
                s, recv = B.chain(f, m)
                if not re.search(r"\.select(?:Distinct)?\s*\(", recv):
                    continue
                e = B.chain_end(f, B.call_end(f, m))
                arg = B.args_of(f, m)[0].strip()
                shape = "knex" if (arg[:1] in "'\"`" or (re.search(r"\bknex\b", f.src) and "drizzle" not in f.src)) else "drizzle"
            else:
                s, e, shape = m.start(), B.chain_end(f, m.end()), "knex"
            whole = code[s:e]
            if s in done or WRITES.search(whole) or ".then(" in whole or ".execute" in whole or not EXECUTED.search(code[max(0, s - 40):s]):
                continue
            if re.search(r"\.(?:count|countDistinct|min|max|sum|avg)\s*\(", whole):
                continue
            done.add(s)
            yield {"pos": m.start() if rx is T_FROM else s, "start": s, "end": e, "shape": shape}
    for m in T_QUERY.finditer(code):
        s, recv = B.chain(f, m)
        if not DRIVER.match(_last(recv)) or "await" not in code[max(0, s - 80):s].split(";")[-1]:
            continue
        fn = f.function(m.start())
        arg_code, arg_text = B.args_of(f, m)
        text = arg_text + "\n" + f.expand(set(re.findall(r"[A-Za-z_$][\w$]*", arg_code)), fn[2] if fn else 0, s)
        if not re.search(r"\bselect\b", text, re.I) or re.search(r"\b(?:insert\s+into|update\s+\w+\s+set|delete\s+from)\b", text, re.I):
            continue
        yield {"pos": m.start(), "end": B.call_end(f, m), "shape": "pg", "member": "rows"}
    for m in T_SQL.finditer(code):
        close = code.find("`", m.end())
        if close < 0 or not EXECUTED.search(code[max(0, m.start() - 40):m.start()]) and not re.search(r"=\s*$", code[max(0, m.start() - 40):m.start()]):
            continue
        if "await" not in code[max(0, m.start() - 80):m.start()].split(";")[-1]:
            continue
        if not re.match(r"\s*(?:select|with)\b", f.text[m.end():close], re.I) or re.match(r"\s*\.\s*execute", code[close + 1:close + 30]):
            continue
        yield {"pos": m.start(), "start": m.start(), "end": close + 1, "shape": "postgres"}


def sites(root: Path, files: list[str]) -> list[dict]:
    return B.sites(root, files, LANG, TRIGGER, fetches, skip=SKIP)
