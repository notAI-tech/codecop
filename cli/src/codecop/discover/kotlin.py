"""Kotlin: jOOQ DSL chains only (`dsl.selectFrom(T).where(T.ID.eq(id)).fetchOne()`, insertInto, update, deleteFrom,
generated `Tables.X` / `X.COLUMN` constants). Each chain is rendered as Java on its own lines (`?.` and `!!` dropped,
trailing lambdas, named arguments, casts and trailing commas removed) and read by the Java jOOQ reader (orm_jooq.py),
so the statements are the same as for Java. SQL text handed to a JDBC sink (Spring `JdbcClient.sql("...")`,
`JdbcTemplate` / `NamedParameterJdbcTemplate.query("...", ...)`, `update`, `queryForObject`, JDBC `prepareStatement`) is
rendered the same way, the call alone (`jdbc.sql(<raw string>.trimIndent())`), with a same-file string `val` / `const val`
kept as a Java constant and `$x` / `${...}` in a string read as a concatenation, and read by the Java string reader.
Not read: a chain kept in a variable and continued later, Exposed, Spring Data or JPA in Kotlin."""

from __future__ import annotations

import re
from pathlib import Path

from .base import RawSite, load_rules, read_text

_START = re.compile(r"(?<![\w.$])([A-Za-z_]\w*)(?:\s|//[^\n]*)*\??\.\s*(select|selectDistinct|selectFrom|selectCount|selectOne|"
                    r"insertInto|update|deleteFrom|delete|mergeInto)\s*\(")
_FUN = re.compile(r"\bfun\s+(?:<[^>]*>\s*)?(?:[\w.]+\.)?([A-Za-z_]\w*)\s*\(")
_CLASS = re.compile(r"^[ \t]*(?:[a-z]+[ \t]+)*(?:class|object|interface)[ \t]+([A-Z]\w*)", re.M)
_PROP = re.compile(r"\b(?:val|var)\s+([a-z_]\w*)\s*:\s*([A-Z][\w.]*)")
_IMPORT = re.compile(r"^\s*(package|import)\s+([\w.]+(?:\.\*)?)\s*(?:as\s+\w+)?\s*;?\s*$")
_CLOSE = {"(": ")", "[": "]", "{": "}"}


def _string_end(s: str, i: int) -> int:
    """Index after the string literal starting at i (a '"' or '\"\"\"')."""
    if s.startswith('"""', i):
        j = s.find('"""', i + 3)
        return len(s) if j < 0 else j + 3
    j = i + 1
    while j < len(s):
        if s[j] == "\\":
            j += 2
            continue
        if s[j] == '"':
            return j + 1
        j += 1
    return j


def _balanced(s: str, i: int) -> int:
    """Index after the bracket group opening at s[i]."""
    stack, j = [_CLOSE[s[i]]], i + 1
    while j < len(s) and stack:
        c = s[j]
        if c == '"':
            j = _string_end(s, j)
            continue
        if s.startswith("//", j):
            j = s.find("\n", j) if s.find("\n", j) >= 0 else len(s)
            continue
        if c in _CLOSE:
            stack.append(_CLOSE[c])
        elif stack and c == stack[-1]:
            stack.pop()
        j += 1
    return j


def _skip(s: str, j: int) -> int:
    while j < len(s):
        if s[j].isspace():
            j += 1
        elif s.startswith("//", j):
            k = s.find("\n", j)
            j = len(s) if k < 0 else k
        else:
            return j
    return j


def chain_end(s: str, i: int) -> int:
    """End of the call chain starting at i: calls, `.name` / `?.name` steps, `!!` and trailing lambdas."""
    j = i
    while j < len(s):
        m = re.match(r"[A-Za-z_`][\w`]*", s[j:])
        if not m:
            return j
        j += m.end()
        while True:
            k = _skip(s, j)
            if k < len(s) and s[k] in "({":
                j = _balanced(s, k)
            elif s.startswith("!!", k):
                j = k + 2
            else:
                break
        k = _skip(s, j)
        if s.startswith("?.", k):
            j = _skip(s, k + 2)
        elif s.startswith(".", k) and not s.startswith("..", k):
            j = _skip(s, k + 1)
        else:
            return j
    return j


def as_java(text: str) -> str:
    """One Kotlin chain as Java text with the same number of lines."""
    out, i, lits = [], 0, []
    while i < len(text):
        c = text[i]
        if c == '"':
            # kept aside while the code around it is rewritten: `c.id` in SQL text is not a property read
            j = _string_end(text, i)
            lit = _java_string(text[i:j])
            lits.append(lit.rstrip("\n"))
            out.append(f"\x00{len(lits) - 1}\x00" + "\n" * (len(lit) - len(lit.rstrip("\n"))))
            i = j
        elif text.startswith("//", i):
            k = text.find("\n", i)
            i = len(text) if k < 0 else k
        elif c == "{":
            j = _balanced(text, i)
            prev = "".join(out).rstrip()
            out.append(("" if prev.endswith(")") else "(null)") + "\n" * text[i:j].count("\n"))
            i = j
        else:
            out.append(c)
            i += 1
    s = "".join(out)
    s = s.replace("?.", ".").replace("!!", "").replace("`", "")
    s = re.sub(r"\.\s*(?:trimIndent|trimMargin|trim)\s*\(\s*(?:\x00\d+\x00)?\s*\)", "", s)     # whitespace only, in SQL
    # jooq-kotlin's condition properties, and a property read as a value (`it.id`, `range.endsAt`): calls, as in Java
    s = re.sub(r"\.(isNull|isNotNull|isTrue|isFalse)\b(?!\s*\()", r".\1()", s)
    s = re.sub(r"(\b[A-Za-z_]\w*\.[a-z]\w*)\b(?!\s*[(.{\w])", r"\1()", s)
    s = re.sub(r"\s+as\??\s+[A-Z][\w.]*(?:<[^<>]*>)?\??", "", s)
    s = re.sub(r",(\s*)\)", r"\1)", s)
    s = re.sub(r"([(,]\s*)[a-z_]\w*\s*=(?!=)\s*", r"\1", s)
    return re.sub(r"\x00(\d+)\x00", lambda m: lits[int(m.group(1))], s)


_TEMPLATE = re.compile(r"\$(?:\{|[A-Za-z_])")


def _java_string(lit: str) -> str:
    """A Kotlin string literal as a Java expression on as many lines: a raw string joined to one line, and a template's
    `$name` / `${expr}` parts as concatenated values (`"a " + name + " b"`), which the Java reader marks as unknown."""
    raw = lit.startswith('"""')
    body = lit[3:-3] if raw else lit[1:-1]
    lines = body.count("\n")
    parts, buf, i = [], [], 0
    while i < len(body):
        c = body[i]
        if c == "\\" and not raw:
            buf.append(body[i:i + 2])
            i += 2
            continue
        if c == "$" and _TEMPLATE.match(body, i):
            if body.startswith("${", i):
                depth, j = 1, i + 2
                while j < len(body) and depth:
                    depth += {"{": 1, "}": -1}.get(body[j], 0)
                    j += 1
                expr = body[i + 2:j - 1].strip()
            else:
                m = re.match(r"\$([A-Za-z_]\w*)", body[i:])
                expr, j = m.group(1), i + m.end()
            if expr == "'$'":
                buf.append("$")
            else:
                parts.append(("s", "".join(buf)))
                parts.append(("e", re.sub(r"\s+", " ", expr).replace("?.", ".").replace("!!", "")))
                buf = []
            i = j
            continue
        buf.append(c)
        i += 1
    parts.append(("s", "".join(buf)))

    def q(t: str) -> str:
        t = t.replace("\n", " ")
        return '"' + (t.replace("\\", "\\\\").replace('"', '\\"') if raw else t) + '"'
    out = " + ".join(q(v) if k == "s" else f"({v})" for k, v in parts if k == "e" or v or len(parts) == 1)
    return (out or '""') + "\n" * lines


# a call that hands SQL text to JDBC: the sink names of the Java rules (bare method names) and JdbcClient's `sql`
_JDBC_IMPORT = re.compile(r"^\s*import\s+(?:org\.springframework\.jdbc|java\.sql|javax\.sql|org\.jdbi|org\.jooq)\b", re.M)
_CONST = re.compile(r"^[ \t]*(?:(?:private|internal|public|protected|const)[ \t]+)*val[ \t]+([A-Za-z_]\w*)(?:[ \t]*:[ \t]*String)?[ \t]*=[ \t]*(?=\")", re.M)


def _sink_names() -> set[str]:
    names = {"sql"}
    for sk in load_rules("java").sinks:
        if sk.engine != "jpql":
            names |= {n for n in sk.names if not n.startswith("@")}
    return names


JDBC_SPANS: dict[str, list[tuple[int, int]]] = {}


def render(text: str) -> tuple[str, list[tuple[int, int]]] | None:
    """The file as Java holding only its imports, jOOQ chains and calls that hand SQL text to JDBC, line for line;
    None when it has none."""
    jooq, jdbc = "org.jooq" in text, bool(_JDBC_IMPORT.search(text))
    if not jooq and not jdbc:
        return None
    lines = text.split("\n")
    java = [""] * len(lines)
    last_import = 0
    for n, line in enumerate(lines):
        m = _IMPORT.match(line)
        if m:
            static = m.group(1) == "import" and re.search(r"\.[A-Z][A-Z0-9_]*$", m.group(2))     # a top-level constant
            java[n] = f"{m.group(1)} {'static ' if static else ''}{m.group(2)};"
            last_import = n
    cls = (_CLASS.search(text) or [None, "KotlinFile"])[1]
    fields = " ".join(f"{t} {name};" for name, t in dict(_PROP.findall(text)).items())
    java[last_import] += f" class {cls} {{ {fields}"
    starts = [0]
    for line in lines:
        starts.append(starts[-1] + len(line) + 1)
    funs = [(m.start(), m.group(1)) for m in _FUN.finditer(text)]
    spans, pos = [], 0
    if jdbc:
        # string constants of the file (`const val FIND = "select ..."`, `private val sql = """..."""`): Java fields
        consts = []
        for m in _CONST.finditer(text):
            end = _string_end(text, m.end())
            k = _skip(text, end)
            if k < len(text) and text[k] in "+.":       # `"a" + B`, `"""...""".trimIndent()`: the whole expression
                end = chain_end(text, k + 1) if text[k] == "." else end
            consts.append(f"static final String {m.group(1)} = {as_java(text[m.end():end])};".replace("\n", " "))
        java[last_import] += " " + " ".join(consts)
        const_names = {m.group(1) for m in _CONST.finditer(text)}
        sinks = _sink_names()
        call = re.compile(r"(?<![\w$])([A-Za-z_]\w*)(?:\s|//[^\n]*)*\??\.\s*(" + "|".join(sorted(sinks)) + r")\s*\(")
        for m in call.finditer(text):
            if m.start() < pos:
                continue
            open_at = m.end() - 1
            end = _balanced(text, open_at)
            first = text[open_at + 1:end - 1].lstrip()
            # SQL text is given here as a string, or a name that holds it (a string constant of the file, a name
            # that says sql / query); a lambda, a class literal, a jOOQ table (`dsl.update(USERS)`) or nothing is not
            nm = re.match(r"([A-Za-z_][\w.]*)\s*[,)+]", first + ")")
            ref = nm.group(1) if nm else ""
            held = ref in const_names or (ref[:1].isupper() and ref.split(".")[-1] in const_names)   # `SQL`, `Queries.FIND`
            if not first or not (first[0] == '"' or held or re.search(r"sql|query|stmt|statement", ref.split(".")[-1], re.I)):
                continue
            pos = end
            name = next((f for at, f in reversed(funs) if at < m.start()), "init")
            line0 = text.count("\n", 0, m.start())
            body = as_java(text[m.start():end]).split("\n")
            body[0] = f" void {name}() {{ Object q = " + body[0]
            body[-1] += "; }"
            for k, part in enumerate(body):
                if line0 + k < len(java):
                    java[line0 + k] += " " + part
            spans.append((line0 + 1, line0 + len(body)))
    JDBC_SPANS[text] = list(spans)      # read by extract: only these lines hold SQL text for the Java string reader
    pos = 0
    for m in (_START.finditer(text) if jooq else ()):
        if m.start() < pos:
            continue
        end = chain_end(text, m.start())
        pos = end
        name = next((f for at, f in reversed(funs) if at < m.start()), "init")
        first = text.count("\n", 0, m.start())
        body = as_java(text[m.start():end]).split("\n")
        body[0] = f" void {name}() {{ Object q = " + body[0]
        body[-1] += "; }"
        for k, part in enumerate(body):
            if first + k < len(java):
                java[first + k] += " " + part
        spans.append((first + 1, first + len(body)))
    if not spans:
        return None
    java[-1] += " }"
    return "\n".join(java), spans


def extract(root: Path, files: list[str], rules=None) -> list[RawSite]:
    from . import java, orm_java
    repo = java.Repo()
    jdbc_lines: dict[str, list[tuple[int, int]]] = {}
    for rel in files:
        text = read_text(root / rel)
        got = render(text) if text else None
        jdbc_lines[rel] = JDBC_SPANS.pop(text, []) if text else []
        if got is None:
            continue
        try:
            repo.add(java.JavaFile(rel, got[0].encode("utf-8"), repo))
        except Exception:   # one unreadable file must not stop the inventory
            continue
    if not repo.files:
        return []
    jrules = rules if rules is not None and rules.sinks else load_rules("java")
    raw: list[RawSite] = []
    for jf in repo.files:       # SQL text handed to a JDBC sink (the jOOQ chains are read by orm_java.extend)
        try:
            raw.extend(x for x in jf.sites(jrules) if any(a <= x.line <= b for a, b in jdbc_lines.get(jf.rel, ())))
        except Exception:
            continue
    kept = list(orm_java.TABLES)    # the Java extractor's tables, not yet collected, are not this pass's to clear
    sites = orm_java.extend(root, repo, jrules, raw, files)
    orm_java.TABLES[:0] = kept
    spans: dict[str, list[tuple[int, int, str]]] = {}
    for s in sites:
        s.language = "kotlin"
        # the rendering holds one class per file: the symbol names the Kotlin class the call is written in
        if s.symbol and "." in s.symbol:
            if s.file not in spans:
                spans[s.file] = class_spans(read_text(root / s.file) or "")
            cls = next((n for a, b, n in reversed(spans[s.file]) if a <= s.line <= b), "")
            if cls:
                s.symbol = cls + "." + s.symbol.rsplit(".", 1)[1]
    return sites


def class_spans(text: str) -> list[tuple[int, int, str]]:
    """(first line, last line, name) of each class, object or interface body, outer ones first."""
    out = []
    for m in _CLASS.finditer(text):
        i = m.end()
        depth = 0
        while i < len(text):        # the body's `{`, past a constructor's parentheses and the supertypes
            c = text[i]
            if c in "([":
                depth += 1
            elif c in ")]":
                depth -= 1
            elif c == "{" and depth <= 0:
                break
            elif c == "\n" and depth <= 0 and re.match(r"\s*(?:@|fun\b|val\b|var\b|class\b|data\b|private\b|object\b|$)", text[i + 1:i + 40]):
                i = -1
                break
            i += 1
        if i < 0 or i >= len(text):
            continue
        end = _balanced(text, i)
        out.append((text.count("\n", 0, m.start()) + 1, text.count("\n", 0, end) + 1, m.group(1)))
    return out


def summary_extras() -> dict:
    from . import orm_java
    return orm_java.summary_extras()
