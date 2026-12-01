"""MyBatis mapper XML: every <select|insert|update|delete id=...> statement as a site, with its dynamic SQL rendered.

A mapper file (`<mapper namespace="...">`) is read with the standard library's expat (no DTD is fetched). Each
statement becomes one site per variant, at the statement tag's line, with sink `namespace.id`:

* `#{x}` (a bound value) becomes the value part «x»; `${x}` (text pasted into the SQL) becomes the run-time part «x»
  and the site's mechanism is `orm_raw_fragment`.
* `<include refid>` is inlined from `<sql id>` of the same mapper or of another namespace, with its `<property>`
  values substituted for `${name}`.
* `<where>`, `<set>` and `<trim prefix suffix prefixOverrides suffixOverrides>` behave as MyBatis does.
* `<if>` and `<choose><when><otherwise>` give a family of variants: the base (every `<if>` false, every
  `<choose>` on its `<otherwise>`), then one alternative at a time (one `<if>` true with the ones around it, one
  `<when>` taken), never every combination. Capped by `[discover] max_variants`; the condition of each variant is in
  the site's orm notes.
* `<foreach>` over a single bound value is the value list `(«collection»)`; any other body is rendered once.
* `<bind>` and `<selectKey>` are left out of the statement text.

The parsed mappers are also what `orm_mybatis` links the Java mapper calls to (`load`), and their result maps give
column lists for the tables the statements read (`tables`).
"""

from __future__ import annotations

import re
import xml.parsers.expat
from pathlib import Path

from .base import RawSite, is_test_path, read_text, trim

# ---- the tree ---------------------------------------------------------------------------------------------------


class El:
    __slots__ = ("tag", "attrs", "children", "line", "end_line")

    def __init__(self, tag: str, attrs: dict, line: int):
        self.tag, self.attrs, self.line, self.end_line = tag, attrs, line, line
        self.children: list = []      # El or str


def parse(text: str) -> El | None:
    """The document as a tree with line numbers, or None when it is not well-formed XML."""
    p = xml.parsers.expat.ParserCreate()
    root = El("#doc", {}, 1)
    stack = [root]

    def start(tag, attrs):
        el = El(tag, attrs, p.CurrentLineNumber)
        stack[-1].children.append(el)
        stack.append(el)

    def end(tag):
        el = stack.pop()
        el.end_line = p.CurrentLineNumber

    def chars(data):
        kids = stack[-1].children
        if kids and isinstance(kids[-1], str):
            kids[-1] += data
        else:
            kids.append(data)

    p.StartElementHandler, p.EndElementHandler, p.CharacterDataHandler = start, end, chars
    p.UseForeignDTD(False)
    try:
        p.Parse(text, True)
    except xml.parsers.expat.ExpatError:
        return None
    return root


def _find(el: El, tag: str) -> El | None:
    for c in el.children:
        if isinstance(c, El) and c.tag == tag:
            return c
    return None


# ---- mappers ----------------------------------------------------------------------------------------------------
STATEMENT_TAGS = ("select", "insert", "update", "delete")


class Stmt:
    __slots__ = ("mapper", "id", "op", "el", "line", "end_line", "variants", "more", "dollar", "table", "model",
                 "database_id", "result_map")

    def __init__(self, mapper: "Mapper", el: El):
        self.mapper, self.el = mapper, el
        self.id = el.attrs.get("id", "")
        self.op = el.tag
        self.line, self.end_line = el.line, el.end_line
        self.variants: list[tuple[str, str]] = []   # (sql, condition)
        self.more = 0                               # alternatives past the cap
        self.dollar = False
        self.table = ""
        typ = el.attrs.get("resultType") or el.attrs.get("parameterType") or ""
        self.model = typ.rsplit(".", 1)[-1]
        self.database_id = el.attrs.get("databaseId", "")
        self.result_map = el.attrs.get("resultMap", "")


class Mapper:
    def __init__(self, rel: str, namespace: str, root: El):
        self.rel, self.namespace, self.root = rel, namespace, root
        self.sql: dict[str, El] = {}
        self.result_maps: dict[str, El] = {}
        self.statements: list[Stmt] = []
        self.by_id: dict[str, list[Stmt]] = {}


_CACHE: dict[tuple, dict[str, list[Mapper]]] = {}


def is_mapper_text(text: str) -> bool:
    return "<mapper" in text and ("mybatis" in text or "ibatis" in text or re.search(r"<mapper\s+namespace\s*=", text) is not None)


def load(root: Path, files: list[str]) -> dict[str, list[Mapper]]:
    """Every mapper of the repository by namespace (several files may share one), rendered. Cached per run."""
    key = (str(root), len(files), files[0] if files else "", files[-1] if files else "")
    got = _CACHE.get(key)
    if got is not None:
        return got
    _CACHE.clear()
    out: dict[str, list[Mapper]] = {}
    for rel in files:
        if not rel.endswith(".xml"):
            continue
        text = read_text(root / rel)
        if text is None or not is_mapper_text(text):
            continue
        doc = parse(text)
        mapper_el = _find(doc, "mapper") if doc is not None else None
        if mapper_el is None:
            continue
        m = Mapper(rel, mapper_el.attrs.get("namespace", ""), mapper_el)
        for c in mapper_el.children:
            if not isinstance(c, El):
                continue
            if c.tag == "sql" and c.attrs.get("id"):
                m.sql[c.attrs["id"]] = c
            elif c.tag == "resultMap" and c.attrs.get("id"):
                m.result_maps[c.attrs["id"]] = c
            elif c.tag in STATEMENT_TAGS and c.attrs.get("id"):
                s = Stmt(m, c)
                m.statements.append(s)
                m.by_id.setdefault(s.id, []).append(s)
        out.setdefault(m.namespace, []).append(m)
    for mappers in out.values():
        for m in mappers:
            for s in m.statements:
                try:
                    render_statement(s, out)
                except RecursionError:
                    s.variants = []
    _CACHE[key] = out
    return out


# ---- dynamic SQL ------------------------------------------------------------------------------------------------
BIND = re.compile(r"#\{\s*([^},]*?)\s*(?:,[^}]*)?\}")
PASTE = re.compile(r"\$\{\s*([^}]*?)\s*\}")
MAX_INCLUDE_DEPTH = 12
DECISIONS = ("if", "choose")


def _inline(el: El, mappers: dict, mapper: Mapper, props: dict, depth: int = 0) -> list:
    """The children of `el` with every <include> replaced by its fragment (copied, so each use is its own node)."""
    out: list = []
    for c in el.children:
        if isinstance(c, str):
            out.append(_props(c, props))
            continue
        if c.tag == "include":
            frag, owner = _fragment(c.attrs.get("refid", ""), mappers, mapper)
            if frag is None or depth > MAX_INCLUDE_DEPTH:
                out.append("«include " + c.attrs.get("refid", "") + "»")
                continue
            inner = dict(props)
            for p in c.children:
                if isinstance(p, El) and p.tag == "property":
                    inner[p.attrs.get("name", "")] = _props(p.attrs.get("value", ""), props)
            out.extend(_inline(frag, mappers, owner, inner, depth + 1))
            continue
        if c.tag in ("bind", "selectKey"):
            continue
        copy = El(c.tag, {k: _props(v, props) for k, v in c.attrs.items()}, c.line)
        copy.children = _inline(c, mappers, mapper, props, depth)
        out.append(copy)
    return out


def _props(text: str, props: dict) -> str:
    if not props or "${" not in text:
        return text
    return PASTE.sub(lambda m: props.get(m.group(1), m.group(0)), text)


def _fragment(refid: str, mappers: dict, mapper: Mapper) -> tuple[El | None, Mapper]:
    if refid in mapper.sql:
        return mapper.sql[refid], mapper
    for m in mappers.get(mapper.namespace, ()):
        if refid in m.sql:
            return m.sql[refid], m
    ns, _, sid = refid.rpartition(".")
    for m in mappers.get(ns, ()):
        if sid in m.sql:
            return m.sql[sid], m
    return None, mapper


def _decisions(nodes: list, parents: tuple, out: list) -> None:
    """Every <if> and <choose> in document order, with the decisions that enclose it: (node, parents)."""
    for n in nodes:
        if not isinstance(n, El):
            continue
        if n.tag == "if" and _always(n):
            _decisions(n.children, parents, out)
        elif n.tag == "if":
            out.append((n, parents))
            _decisions(n.children, parents + ((n, True),), out)
        elif n.tag == "choose":
            out.append((n, parents))
            branches = [b for b in n.children if isinstance(b, El) and b.tag in ("when", "otherwise")]
            for k, b in enumerate(branches):
                _decisions(b.children, parents + ((n, k),), out)
        else:
            _decisions(n.children, parents, out)


def _always(n: El) -> bool:
    """`<if test="_parameter != null">`: MyBatis passes the parameter object, so the condition holds whenever the
    statement is called with one (MyBatis Generator wraps every Example clause in it)."""
    return _ws(n.attrs.get("test", "")) in ("_parameter != null", "_parameter!=null")


def _ws(text: str) -> str:
    return " ".join(text.split())


class _Render:
    def __init__(self, choice: dict):
        self.choice = choice      # id(node) -> True for an <if>, branch index for a <choose>
        self.dollar = False

    def nodes(self, nodes: list, items: dict) -> str:
        return " ".join(p for p in (self.node(n, items) for n in nodes) if p)

    def node(self, n, items: dict) -> str:
        if isinstance(n, str):
            return self.text(n, items)
        t = n.tag
        if t == "if":
            return self.nodes(n.children, items) if self.choice.get(id(n)) is True or _always(n) else ""
        if t == "choose":
            branches = [b for b in n.children if isinstance(b, El) and b.tag in ("when", "otherwise")]
            pick = self.choice.get(id(n))
            if pick is None:
                pick = next((k for k, b in enumerate(branches) if b.tag == "otherwise"), None)
            return self.nodes(branches[pick].children, items) if pick is not None and pick < len(branches) else ""
        if t in ("where", "set", "trim"):
            if t == "where":
                prefix, suffix, pre_over, suf_over = "WHERE", "", "AND |OR |AND\n|OR\n", ""
            elif t == "set":
                prefix, suffix, pre_over, suf_over = "SET", "", "", ","
            else:
                a = n.attrs
                prefix, suffix = a.get("prefix", ""), a.get("suffix", "")
                pre_over, suf_over = a.get("prefixOverrides", ""), a.get("suffixOverrides", "")
            body = _ws(self.nodes(n.children, items))
            body = _strip_over(body, pre_over, suf_over)
            if not body:
                return ""
            return " ".join(p for p in (prefix, body, suffix) if p)
        if t == "foreach":
            a = n.attrs
            coll = a.get("collection", "list")
            item = a.get("item", "item")
            body = _ws(self.nodes(n.children, {**items, item: coll}))
            if re.fullmatch(r"«[^»]*»", body) and (body[1:-1] == coll or body[1:-1].startswith(coll + ".")
                                                   or body[1:-1].startswith(coll + "[")):
                body = "«" + coll + "»"         # a list of single values: one value list, any length
            return a.get("open", "") + body + a.get("close", "")
        if t in ("when", "otherwise"):
            return self.nodes(n.children, items)
        return self.nodes(n.children, items)

    def text(self, s: str, items: dict) -> str:
        def bind(m: re.Match) -> str:
            name = m.group(1).strip()
            head, dot, rest = name.partition(".")
            if head in items:
                name = items[head] + dot + rest if dot else items[head]
            return "«" + name.replace("»", ">") + "»"

        def paste(m: re.Match) -> str:
            self.dollar = True
            return bind(m)
        s = BIND.sub(bind, s)
        s = PASTE.sub(paste, s)
        return s


def _strip_over(body: str, pre: str, suf: str) -> str:
    for o in [x for x in pre.split("|") if x.strip()]:
        if body.upper().startswith(o.strip().upper() + " ") or body.upper() == o.strip().upper():
            body = body[len(o.strip()):].lstrip()
            break
    for o in [x for x in suf.split("|") if x.strip()]:
        if body.upper().endswith(o.strip().upper()):
            body = body[: len(body) - len(o.strip())].rstrip()
            break
    return body


def _max_variants() -> int:
    from .arms import max_variants
    return max_variants()


def render_family(nodes: list) -> tuple[list[tuple[str, str]], int, bool]:
    """(variants [(sql, condition)], alternatives left out past the cap, `${}` seen)."""
    points: list = []
    _decisions(nodes, (), points)
    # Decisions on the same condition are one decision: an insertSelective's `<if test="name != null">` around the
    # column and around its value go together.
    same: dict[tuple, list[El]] = {}
    for node, _ in points:
        same.setdefault(_key(node), []).append(node)

    def taking(node: El, value) -> dict:
        return {id(n): value for n in same[_key(node)]}

    plans: list[tuple[dict, str]] = [({}, "")]
    every: dict = {}
    for node, _ in points:
        every.update(taking(node, True if node.tag == "if" else 0))
    if points:
        plans.append((every, "every optional part present"))
    done: set = set()
    for node, parents in points:
        if (_key(node), node.tag) in done and node.tag == "if":
            continue
        base: dict = {}
        for p, v in parents:
            base.update(taking(p, v))
        conds = [_cond(p, v) for p, v in parents]
        if node.tag == "if":
            done.add((_key(node), "if"))
            plans.append(({**base, **taking(node, True)}, " and ".join(conds + [_cond(node, True)])))
        else:
            branches = [b for b in node.children if isinstance(b, El) and b.tag in ("when", "otherwise")]
            for k, b in enumerate(branches):
                if b.tag == "when":
                    plans.append(({**base, **taking(node, k)}, " and ".join(conds + [_cond(node, k)])))
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    dollar = False
    limit = max(1, _max_variants())
    more = 0
    for choice, cond in plans:
        r = _Render(choice)
        sql = _tidy(r.nodes(nodes, {}))
        dollar = dollar or r.dollar
        if not sql or sql in seen or not _complete(sql):
            continue
        seen.add(sql)
        if len(out) >= limit:
            more += 1
            continue
        out.append((sql, cond or "base: every optional part left out"))
    return out, more, dollar


def _key(node: El) -> tuple:
    if node.tag == "if":
        return ("if", _ws(node.attrs.get("test", "")))
    return ("choose",) + tuple(_ws(b.attrs.get("test", "")) for b in node.children if isinstance(b, El) and b.tag == "when")


def _cond(node: El, value) -> str:
    if node.tag == "if":
        return "if " + _ws(node.attrs.get("test", ""))
    branches = [b for b in node.children if isinstance(b, El) and b.tag in ("when", "otherwise")]
    b = branches[value] if isinstance(value, int) and value < len(branches) else None
    if b is None or b.tag == "otherwise":
        return "otherwise"
    return "when " + _ws(b.attrs.get("test", ""))


def _tidy(sql: str) -> str:
    sql = _ws(sql)
    sql = re.sub(r"\(\s+", "(", sql)
    sql = re.sub(r"\s+\)", ")", sql)
    sql = re.sub(r"\s+,", ",", sql)
    return sql.strip().rstrip(";").strip()


def _complete(sql: str) -> bool:
    """A variant that MyBatis would send: an UPDATE needs its SET list, an INSERT its column list."""
    if re.match(r"(?is)^update\s+\S+\s*(where\b|$)", sql):
        return False
    if re.search(r"(?i)\bvalues\s*$|\(\s*\)\s*values", sql):
        return False
    if re.match(r"(?is)^\s*insert\b", sql) and not re.search(r"(?i)\b(values|select|set|default)\b", sql):
        return False
    return True


TABLE_RX = {"select": re.compile(r"(?is)\bfrom\s+([`\"\w.]+)"), "insert": re.compile(r"(?is)\binto\s+([`\"\w.]+)"),
            "update": re.compile(r"(?is)^\s*update\s+([`\"\w.]+)"), "delete": re.compile(r"(?is)\bfrom\s+([`\"\w.]+)")}


def render_statement(s: Stmt, mappers: dict) -> None:
    nodes = _inline(s.el, mappers, s.mapper, {})
    s.variants, s.more, s.dollar = render_family(nodes)
    if s.variants:
        m = TABLE_RX[s.op].search(s.variants[0][0])
        if m:
            s.table = m.group(1).strip("`\"")


def engine_of(database_id: str) -> str:
    d = database_id.lower()
    if d.startswith(("mysql", "mariadb")):
        return "mysql"
    if d.startswith(("pg", "postgres")):
        return "postgres"
    if d.startswith("sqlite"):
        return "sqlite"
    return ""


def mechanism(s: Stmt) -> str:
    return "orm_raw_fragment" if s.dollar else "sqlfile_query"


def notes(s: Stmt, cond: str, n: int) -> list[str]:
    out = []
    if n > 1 or s.more:
        out.append(f"variant: {trim(cond, 200)}")
    if s.more:
        out.append(f"{s.more} more variants past [discover] max_variants")
    if s.dollar:
        out.append("${...} pastes text into the statement at run time")
    if s.database_id:
        out.append(f"databaseId {s.database_id}")
    return out


# ---- sites ------------------------------------------------------------------------------------------------------
STATS_LAST: dict = {}


def extract(root: Path, files: list[str], rules) -> list[RawSite]:
    mappers = load(root, files)
    out: list[RawSite] = []
    seen = unrendered = 0
    for group in mappers.values():
        for m in group:
            test = is_test_path(m.rel)
            for s in m.statements:
                seen += 1
                if not s.variants:
                    unrendered += 1
                    continue
                for sql, cond in s.variants:
                    orm = {"library": "mybatis", "model_or_table": s.table or s.model, "operation": s.op,
                           "confidence": "high" if len(s.variants) == 1 and not s.dollar else "medium",
                           "mechanism": mechanism(s)}
                    ns = notes(s, cond, len(s.variants))
                    if ns:
                        orm["notes"] = "; ".join(ns)
                    out.append(RawSite(
                        file=m.rel, line=s.line, end_line=s.end_line, language="xml", kind="call",
                        sink=trim(f"{m.namespace.rsplit('.', 1)[-1]}.{s.id}", 80), symbol=f"{m.namespace}.{s.id}",
                        sql=sql, resolution="orm", expr=trim(f"<{s.op} id=\"{s.id}\">"), in_loop=False,
                        engine_hint=engine_of(s.database_id), is_test=test, known_sink=True, orm=orm))
    STATS_LAST.clear()
    STATS_LAST.update({"statements": seen, "not_rendered": unrendered, "sites": len(out)})
    return out


def summary_extras() -> dict:
    if not STATS_LAST.get("statements"):
        return {}
    n, bad = STATS_LAST["statements"], STATS_LAST["not_rendered"]
    reasons = {"statement renders to no complete SQL": bad} if bad else {}
    return {"orm_coverage": {"mybatis-xml": {"calls": n, "translated": n - bad, "sites": STATS_LAST.get("sites", 0), "not_translated": bad,
                                             "reasons": reasons}}}


# ---- tables from result maps ------------------------------------------------------------------------------------
JDBC_TYPES = {"BIGINT": "bigint", "INTEGER": "integer", "INT": "integer", "SMALLINT": "smallint", "TINYINT": "smallint",
              "BIT": "boolean", "BOOLEAN": "boolean", "VARCHAR": "varchar", "CHAR": "char", "LONGVARCHAR": "text",
              "CLOB": "text", "NVARCHAR": "varchar", "DECIMAL": "decimal", "NUMERIC": "numeric", "DOUBLE": "double precision",
              "FLOAT": "real", "REAL": "real", "DATE": "date", "TIME": "time", "TIMESTAMP": "timestamp",
              "BLOB": "bytea", "LONGVARBINARY": "bytea", "VARBINARY": "bytea", "BINARY": "bytea", "OTHER": ""}


def tables() -> list:
    """A table per single-table SELECT that maps its rows with a result map: the map's columns with their JDBC types.
    Real DDL in the repository is preferred by the schema merge when both exist."""
    from .schema import Table
    out: dict[str, Table] = {}
    for group in _CACHE.get(next(iter(_CACHE), None), {}).values() if _CACHE else ():
        for m in group:
            if is_test_path(m.rel):
                continue
            for s in m.statements:
                if s.op != "select" or not s.result_map or not s.table or not s.variants:
                    continue
                sql = s.variants[0][0]
                if re.search(r"(?i)\bjoin\b|\bfrom\s+[\w.`\"]+\s*(?:\w+\s*)?,", sql):
                    continue
                rm = m.result_maps.get(s.result_map)
                if rm is None:
                    continue
                cols = []
                for c in rm.children:
                    if isinstance(c, El) and c.tag in ("id", "result") and c.attrs.get("column"):
                        cols.append({"name": c.attrs["column"], "type": JDBC_TYPES.get(c.attrs.get("jdbcType", "").upper(), "")})
                if not cols or s.table in out:
                    continue
                out[s.table] = Table(name=s.table, columns=cols, defined_at=[f"{m.rel}:{rm.line}"])
    return list(out.values())
