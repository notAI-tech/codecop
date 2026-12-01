"""JDBI, StringTemplate and SQL kept outside Java code.

* StringTemplate text in SQL (`<if(x)> ... <endif>`, `<name>`, `<items:{i | ...}>`): rendered so the statement
  parses. An attribute becomes a «run-time part»; an optional block becomes one «if(cond): ...» run-time part; an
  if / else chain, where exactly one arm is always taken, yields one statement per arm (chains on the same
  conditions vary together), capped by `[discover] max_variants`; past the cap the first arm is kept and the
  others are named in an «or: ...» part.
* StringTemplate group files (`Dao.sql.stg`) of DAO interfaces that use a template locator
  (`@UseStringTemplateSqlLocator`, `@UseStringTemplate3StatementLocator`, Kill Bill's
  `@KillBillSqlDaoStringTemplate`): each `@SqlQuery` / `@SqlUpdate` / `@SqlBatch` method is linked to the template
  it names, rendered through the group and its imports, so the site has SQL and a caller. A method inherited from
  a generic base DAO is rendered once per concrete DAO, with that DAO's templates.
* `handle.createQuery(...)` in a file that uses JDBI is SQL, not JPQL.
* JDO queries and MyBatis XML mapper statements are counted, not translated.
"""

from __future__ import annotations

import os
import re
from itertools import product

from tree_sitter import Node

from .base import PLACEHOLDER, RawSite, is_test_path, read_text, trim

# The longest text kept inside one «if(...): ...» run-time part. A setting: `[discover] orm_template_marker_chars`.
DEFAULT_MARKER_CHARS = 4000
MARKER_CHARS = DEFAULT_MARKER_CHARS
# How deep template calls are followed in a group file. A setting: `[discover] orm_template_depth`.
DEFAULT_TEMPLATE_DEPTH = 24
TEMPLATE_DEPTH = DEFAULT_TEMPLATE_DEPTH

LOCATOR_ANNOS = {"UseStringTemplateSqlLocator", "UseStringTemplate3StatementLocator", "UseStringTemplateEngine",
                 "KillBillSqlDaoStringTemplate", "UseST4StatementLocator", "UseStringTemplateStatementLocator",
                 "ExternalizedSqlViaStringTemplate3"}
SQL_ANNOS = {"SqlQuery", "SqlUpdate", "SqlBatch", "SqlCall", "SqlScript"}
ST_HINT = re.compile(r"<(?:if\(|else>|endif>|elseif\()")
ST_ATTR = re.compile(r"<[A-Za-z_][\w.]*(?:\([^<>]*\))?(?:\s*;[^<>]*)?>|<[A-Za-z_]\w*\s*:\s*\{")


def _txt(node: Node | None) -> str:
    return node.text.decode("utf-8", "replace") if node is not None else ""


def _max_variants() -> int:
    from . import go as go_mod
    return go_mod.MAX_VARIANTS


# ------------------------------------------------------------------------------------ StringTemplate text
class TNode:
    __slots__ = ("kind", "text", "args", "arms", "other", "body", "var")

    def __init__(self, kind: str, text: str = "", args: str = "", arms=None, other=None, body=None, var: str = ""):
        self.kind = kind          # text | attr | call | if | iter
        self.text = text          # text; attribute or template name
        self.args = args
        self.arms = arms or []    # [(condition, [TNode])]
        self.other = other        # the else arm, or None
        self.body = body or []
        self.var = var


_SIMPLE = re.compile(r"([A-Za-z_][\w.]*)(\((?:[^()<>]|\([^()]*\))*\))?(\s*;[^<>]*)?$")


def _find_close(text: str, start: int, opener: str, closer: str) -> int:
    """Index of the delimiter that closes the expression opened just before `start`."""
    depth, i, n = 0, start, len(text)
    quote = ""
    while i < n:
        c = text[i]
        if quote:
            if c == "\\":
                i += 1
            elif c == quote:
                quote = ""
        elif c == '"':
            quote = c
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
        elif text.startswith(closer, i) and depth <= 0:
            return i
        i += 1
    return -1


def parse_template(text: str, left: str = "<", right: str = ">") -> list[TNode]:
    """A template body as a tree. Anything that is not StringTemplate syntax stays text (`a < b`, `<=`)."""
    root: list[TNode] = []
    stack: list[tuple[list[TNode], TNode | None]] = [(root, None)]
    cur = root
    i, n = 0, len(text)
    buf: list[str] = []

    def flush() -> None:
        if buf:
            cur.append(TNode("text", "".join(buf)))
            buf.clear()

    while i < n:
        c = text[i]
        if c == "\\" and text.startswith(left, i + 1):
            buf.append(left)
            i += 1 + len(left)
            continue
        if not text.startswith(left, i):
            buf.append(c)
            i += 1
            continue
        j = i + len(left)
        if text.startswith("!", j):                      # <! comment !>
            end = text.find("!" + right, j)
            if end >= 0:
                i = end + 1 + len(right)
                continue
        if text.startswith("\\", j):                     # <\n>, <\\>: an escape, no output
            end = text.find(right, j)
            if end >= 0 and end - j <= 4:
                i = end + len(right)
                continue
        end = _find_close(text, j, left, right)
        inner = text[j:end] if end >= 0 else ""
        m = re.match(r"(if|elseif)\s*\((.*)\)\s*$", inner, re.S)
        if m and "\n" not in inner:
            flush()
            if m.group(1) == "if":
                node = TNode("if", arms=[(m.group(2).strip(), [])])
                cur.append(node)
                stack.append((cur, node))
                cur = node.arms[-1][1]
            elif stack[-1][1] is not None:
                node = stack[-1][1]
                node.arms.append((m.group(2).strip(), []))
                cur = node.arms[-1][1]
            i = end + len(right)
            continue
        if inner.strip() == "else" and stack[-1][1] is not None:
            flush()
            node = stack[-1][1]
            node.other = []
            cur = node.other
            i = end + len(right)
            continue
        if inner.strip() == "endif" and stack[-1][1] is not None:
            flush()
            cur = stack.pop()[0]
            i = end + len(right)
            continue
        it = re.match(r"([A-Za-z_][\w.]*)\s*:\s*\{\s*(?:(\w+)\s*\|)?(.*)\}\s*(?:;.*)?$", inner, re.S)
        if it:
            flush()
            cur.append(TNode("iter", it.group(1), var=it.group(2) or "it", body=parse_template(it.group(3), left, right)))
            i = end + len(right)
            continue
        sm = _SIMPLE.match(inner.strip()) if end >= 0 and "\n" not in inner else None
        if sm:
            flush()
            if sm.group(2) is not None:
                cur.append(TNode("call", sm.group(1), sm.group(2)[1:-1]))
            else:
                cur.append(TNode("attr", sm.group(1)))
            i = end + len(right)
            continue
        buf.append(c)
        i += 1
    flush()
    return root


def _chains(nodes: list[TNode], out: list[tuple]) -> None:
    for n in nodes:
        if n.kind == "if":
            if n.other is not None:
                sig = tuple(c for c, _ in n.arms)
                if sig not in [s for s, _ in out]:
                    out.append((sig, len(n.arms) + 1))
            for _, body in n.arms:
                _chains(body, out)
            if n.other is not None:
                _chains(n.other, out)
        elif n.kind == "iter":
            _chains(n.body, out)


def _flat(text: str) -> str:
    return " ".join(text.replace("«", "<").replace("»", ">").split())


class Group:
    """A StringTemplate group file: named templates, and the groups it imports."""

    def __init__(self, path: str = ""):
        self.path = path
        self.templates: dict[str, tuple[list[str], str]] = {}      # name -> (parameter names, body)
        self.imports: list["Group"] = []
        self.left, self.right = "<", ">"
        self._parsed: dict[str, list[TNode]] = {}

    def lookup(self, name: str, seen: set | None = None) -> tuple["Group", list[str], str] | None:
        seen = seen or set()
        if id(self) in seen:
            return None
        seen.add(id(self))
        if name in self.templates:
            params, body = self.templates[name]
            return self, params, body
        for g in self.imports:
            hit = g.lookup(name, seen)
            if hit is not None:
                return hit
        return None

    def tree(self, name: str, body: str) -> list[TNode]:
        t = self._parsed.get(name)
        if t is None:
            t = parse_template(body, self.left, self.right)
            self._parsed[name] = t
        return t

    def names(self) -> list[str]:
        return list(self.templates)


_GROUP_DEF = re.compile(r"(?m)^[ \t]*([A-Za-z_]\w*)\s*\(([^()]*)\)\s*::=\s*")
_GROUP_IMPORT = re.compile(r'(?m)^\s*import\s+"([^"]+)"')
_GROUP_DELIMS = re.compile(r'(?m)^\s*delimiters\s+"([^"]+)"\s*,\s*"([^"]+)"')


def parse_group(text: str, path: str = "") -> tuple[Group, list[str]]:
    g = Group(path)
    dm = _GROUP_DELIMS.search(text)
    if dm:
        g.left, g.right = dm.group(1), dm.group(2)
    imports = _GROUP_IMPORT.findall(text)
    pos = 0
    while True:
        m = _GROUP_DEF.search(text, pos)
        if m is None:
            break
        i = m.end()
        body = None
        for opener, closer in (("<<", ">>"), ("<%", "%>")):
            if text.startswith(opener, i):
                end = text.find(closer + "\n", i)
                if end < 0:
                    end = text.rfind(closer, i) if text.rstrip().endswith(closer) else text.find(closer, i)
                if end >= 0:
                    body, pos = text[i + 2:end], end + 2
                break
        else:
            if text.startswith('"', i):
                sm = re.compile(r'"((?:[^"\\]|\\.)*)"').match(text, i)
                if sm:
                    body, pos = re.sub(r"\\(.)", r"\1", sm.group(1)), sm.end()
        if body is None:
            pos = m.end()
            continue
        params = [p.split("=")[0].strip() for p in m.group(2).split(",") if p.strip()]
        g.templates[m.group(1)] = (params, body.strip("\n"))
    return g, imports


class Renderer:
    def __init__(self, group: Group | None = None, defines: bool = True):
        self.group = group
        self.defines = defines
        self.over_cap = False
        self._depth = 0

    def render(self, nodes: list[TNode], scope: dict[str, str | None], decisions: dict[tuple, int], depth: int = 0) -> str:
        out: list[str] = []
        for n in nodes:
            if n.kind == "text":
                out.append(n.text)
            elif n.kind == "attr":
                out.append(self._attr(n.text, scope))
            elif n.kind == "call":
                out.append(self._call(n, scope, decisions, depth))
            elif n.kind == "iter":
                inner = dict(scope)
                inner[n.var] = None
                inner["\0loop"] = n.var
                out.append(self.render(n.body, inner, decisions, depth))
            elif n.kind == "if":
                out.append(self._if(n, scope, decisions, depth))
        return "".join(out)

    def _attr(self, name: str, scope: dict) -> str:
        head = name.split(".")[0]
        if head in scope:
            value = scope[head]
            if value is None:           # a loop variable: its counters print nothing, its fields are run-time values
                prop = name.split(".", 1)[1] if "." in name else ""
                return "" if prop in ("index", "i", "i0", "hasNext", "first", "last") else "«" + name + "»"
            return value if "." not in name else "«" + name + "»"
        return "«" + name + "»"

    def _args(self, text: str, scope: dict, decisions: dict, depth: int) -> list[str]:
        out, cur, d, quote = [], [], 0, ""
        for c in text:
            if quote:
                cur.append(c)
                if c == quote:
                    quote = ""
            elif c == '"':
                quote = c
                cur.append(c)
            elif c == "(":
                d += 1
                cur.append(c)
            elif c == ")":
                d -= 1
                cur.append(c)
            elif c == "," and d == 0:
                out.append("".join(cur).strip())
                cur = []
            else:
                cur.append(c)
        if "".join(cur).strip():
            out.append("".join(cur).strip())
        values = []
        for a in out:
            a = re.sub(r"^\w+\s*=\s*", "", a)
            while a.startswith("(") and a.endswith(")"):
                a = a[1:-1].strip()
            if a.startswith('"') and a.endswith('"'):
                values.append(a[1:-1])
            else:
                sub = parse_template("<" + a + ">")
                values.append(self.render(sub, scope, decisions, depth + 1))
        return values

    def _call(self, n: TNode, scope: dict, decisions: dict, depth: int) -> str:
        hit = self.group.lookup(n.text) if self.group is not None else None
        if hit is None or depth > TEMPLATE_DEPTH:
            return "«" + n.text + "(" + _flat(n.args) + ")»"
        owner, params, body = hit
        values = self._args(n.args, scope, decisions, depth)
        inner: dict[str, str | None] = {p: (values[k] if k < len(values) else "") for k, p in enumerate(params)}
        return self.render(owner.tree(n.text, body), inner, decisions, depth + 1)

    def _truth(self, cond: str, scope: dict) -> bool | None:
        """A condition on a template parameter bound to a literal is decided here; anything else at run time."""
        neg = cond.startswith("!")
        name = cond.lstrip("!").strip()
        head, _, prop = name.partition(".")
        if head in scope and scope[head] is None and prop in ("hasNext", "first", "last", "index", "i", "i0"):
            return neg                  # the body of an iteration is rendered once, as its only item
        if re.fullmatch(r"\w+", name) and name in scope and scope[name] is not None and "«" not in scope[name]:
            return bool(scope[name]) != neg
        call = re.fullmatch(r"(\w+)\((.*)\)", name, re.S)
        if call and self.group is not None and self.group.lookup(call.group(1)) is not None and self._depth < TEMPLATE_DEPTH:
            self._depth += 1
            try:
                text = self._call(TNode("call", call.group(1), call.group(2)), scope, {}, 1)
            finally:
                self._depth -= 1
            if "«" not in text:
                return bool(text.strip()) != neg
        return None

    def _if(self, n: TNode, scope: dict, decisions: dict, depth: int) -> str:
        for k, (cond, body) in enumerate(n.arms):
            known = self._truth(cond, scope)
            if known is True:
                return self.render(body, scope, decisions, depth)
            if known is None:
                break
        else:
            return self.render(n.other, scope, decisions, depth) if n.other is not None else ""
        arms = [(c, b) for c, b in n.arms if self._truth(c, scope) is not False]
        if n.other is None:
            parts = []
            for i, (cond, body) in enumerate(arms):
                text = _flat(self.render(body, scope, decisions, depth))
                parts.append(("if" if i == 0 else "elseif") + f"({_flat(cond)}): {text}")
            marker = "; ".join(parts)
            if len(marker) > MARKER_CHARS:
                marker = marker[: MARKER_CHARS - 1] + "…"
            return " «" + marker + "» "
        sig = tuple(c for c, _ in n.arms)
        bodies = [b for _, b in arms] + [n.other]
        if self.over_cap:
            first = self.render(bodies[0], scope, decisions, depth)
            rest = " ".join("«or: " + trim(_flat(self.render(b, scope, decisions, depth)), MARKER_CHARS) + "»" for b in bodies[1:])
            return first + " " + rest + " "
        pick = min(decisions.get(sig, 0), len(bodies) - 1)
        return self.render(bodies[pick], scope, decisions, depth)

    def variants(self, nodes: list[TNode], scope: dict | None = None) -> list[str]:
        """Every statement the template can produce through its if / else chains, up to the variant limit."""
        chains: list[tuple] = []
        _chains(nodes, chains)
        total = 1
        for _, count in chains:
            total *= count
        limit = _max_variants()
        if total > limit:
            self.over_cap = True
            return [self.render(nodes, dict(scope or {}), {})]
        out: list[str] = []
        for combo in product(*[range(count) for _, count in chains]):
            text = self.render(nodes, dict(scope or {}), {sig: pick for (sig, _), pick in zip(chains, combo)})
            if text not in out:
                out.append(text)
        return out


def has_template_syntax(sql: str, defines: bool) -> bool:
    return bool(ST_HINT.search(sql)) or (defines and bool(ST_ATTR.search(sql)))


def render_sql(sql: str, defines: bool = True) -> list[str]:
    """SQL with StringTemplate syntax as one or more statements with run-time parts. `defines`: a bare
    `<name>` is an attribute (JDBI @Define, a StringTemplate attribute)."""
    held: list[str] = []

    def hold(m: re.Match) -> str:
        held.append(m.group(0))
        return f"\x00{len(held) - 1}\x00"

    text = PLACEHOLDER.sub(hold, sql)
    nodes = parse_template(text)
    if not defines:
        _plain_attrs(nodes)
    out = []
    for v in Renderer().variants(nodes):
        v = re.sub(r"\x00(\d+)\x00", lambda m: held[int(m.group(1))], v)
        out.append(_tidy(v))
    return out


def _plain_attrs(nodes: list[TNode]) -> None:
    for n in nodes:
        if n.kind in ("attr", "call"):
            n.kind, n.text = "text", "<" + n.text + ("(" + n.args + ")" if n.kind == "call" else "") + ">"
        for _, body in n.arms:
            _plain_attrs(body)
        if n.other:
            _plain_attrs(n.other)
        _plain_attrs(n.body)


def _tidy(text: str) -> str:
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return text.strip().rstrip(";").strip()


# ----------------------------------------------------------------------------------------- group files
def _load_groups(ctx, files: list[str]) -> dict[str, Group]:
    """Every `.stg` group file of the repository, with imports linked, by path."""
    groups: dict[str, Group] = {}
    wanted: dict[str, list[str]] = {}
    for rel in files:
        if not rel.endswith(".stg"):
            continue
        text = read_text(ctx.root / rel)
        if text is None:
            continue
        g, imports = parse_group(text, rel)
        groups[rel] = g
        wanted[rel] = imports
    for rel, imports in wanted.items():
        for imp in imports:
            target = next((p for p in groups if p.endswith("/" + imp) or p == imp), None)
            if target is None:
                base = os.path.basename(imp)
                cands = [p for p in groups if os.path.basename(p) == base]
                target = cands[0] if len(cands) == 1 else None
            if target is not None and target != rel:
                groups[rel].imports.append(groups[target])
    return groups


def _annos(node: Node) -> dict[str, dict[str, Node]]:
    out: dict[str, dict[str, Node]] = {}
    mods = next((c for c in node.children if c.type == "modifiers"), None)
    if mods is None:
        return out
    for a in mods.children:
        if a.type in ("annotation", "marker_annotation"):
            args: dict[str, Node] = {}
            al = a.child_by_field_name("arguments")
            for x in (al.named_children if al is not None else ()):
                if x.type == "element_value_pair":
                    args[_txt(x.child_by_field_name("key"))] = x.child_by_field_name("value")
                elif x.type not in ("line_comment", "block_comment"):
                    args["value"] = x
            out[_txt(a.child_by_field_name("name")).split(".")[-1]] = args
    return out


def _dao_methods(jf, iface: Node) -> list[tuple[Node, str, str]]:
    """(method, annotation, template name) for the SQL-object methods an interface declares."""
    out = []
    body = iface.child_by_field_name("body")
    for meth in (body.named_children if body is not None else ()):
        if meth.type != "method_declaration":
            continue
        an = _annos(meth)
        kind = next((a for a in SQL_ANNOS if a in an), "")
        if not kind:
            continue
        value = an[kind].get("value")
        name = _txt(meth.child_by_field_name("name"))
        template = name
        if value is not None:
            r = None
            try:
                r = jf.resolve(value, value, 0)
            except Exception:
                r = None
            if r is None or r.dynamic:
                continue
            if re.search(r"\s", r.text.strip()):
                continue                       # literal SQL: reported by the annotation sink
            template = r.text.strip()
        out.append((meth, kind, template))
    return out


def link_groups(ctx, stats, files: list[str]) -> None:
    repo = ctx.repo
    daos: list[tuple[object, Node, str]] = []
    for jf in repo.files:
        for name, nodes in jf.classes.items():
            for node in nodes:
                if node.type not in ("interface_declaration", "class_declaration"):
                    continue
                if set(_annos(node)) & LOCATOR_ANNOS:
                    daos.append((jf, node, name))
    if not daos:
        return
    groups = _load_groups(ctx, files)
    by_base: dict[str, list[str]] = {}
    for rel in groups:
        by_base.setdefault(os.path.basename(rel), []).append(rel)

    def group_for(jf, name: str) -> Group | None:
        cands = by_base.get(name + ".sql.stg", []) + by_base.get(name + ".stg", [])
        if len(cands) > 1:
            pkg = next((_txt(c).replace("package", "").strip(" ;\n") for c in jf.root.children if c.type == "package_declaration"), "")
            path = pkg.replace(".", "/")
            narrowed = [c for c in cands if path and path in c]
            cands = narrowed or cands
        return groups[cands[0]] if cands else None

    def inherited(jf, node: Node, depth: int = 0) -> list[tuple[object, Node, str]]:
        out = []
        if depth > 6:
            return out
        for sup in jf.supers(node):
            for sjf, snode in repo.classes.get(sup, ()):
                if snode.type == "interface_declaration":
                    out.append((sjf, snode, sup))
                    out.extend(inherited(sjf, snode, depth + 1))
        return out

    bases = {sname for jf, node, _name in daos for _sjf, _snode, sname in inherited(jf, node)}
    seen_sites: set[tuple] = set()
    for jf, node, name in daos:
        if name in bases and node.child_by_field_name("type_parameters") is not None:
            continue                     # rendered once per concrete DAO that extends it
        g = group_for(jf, name)
        test = is_test_path(jf.rel) or "/src/test/" in "/" + jf.rel
        own = [(jf, node, name)]
        sources = own + inherited(jf, node) if g is not None else own
        done: set[int] = set()
        for sjf, snode, sname in sources:
            if snode.id in done:
                continue
            done.add(snode.id)
            for meth, kind, template in _dao_methods(sjf, snode):
                is_own = sjf is jf and snode.id == node.id
                if is_own:
                    stats.seen("jdbi-stringtemplate", test)
                line = meth.start_point[0] + 1
                if g is None:
                    if is_own:
                        stats.miss("jdbi-stringtemplate", "template group file of the DAO not found", sjf.rel, line, test)
                    continue
                hit = g.lookup(template)
                if hit is None:
                    if is_own:
                        stats.miss("jdbi-stringtemplate", "template not found in the group or its imports", sjf.rel, line, test)
                    continue
                owner, params, body = hit
                r = Renderer(g)
                try:
                    texts = r.variants(owner.tree(template, body), {p: "«" + p + "»" for p in params})
                except RecursionError:
                    if is_own:
                        stats.miss("jdbi-stringtemplate", "template nested too deeply", sjf.rel, line, test)
                    continue
                texts = [t for t in (_tidy(x) for x in texts) if t]
                name_node = meth.child_by_field_name("name")
                n = 0
                for text in texts:
                    key = (sjf.rel, line, text)
                    if key in seen_sites:
                        continue
                    seen_sites.add(key)
                    dynamic = bool(PLACEHOLDER.search(text))
                    s = RawSite(
                        file=sjf.rel, line=name_node.start_point[0] + 1, end_line=meth.end_point[0] + 1, language="java",
                        kind="call", sink="@" + kind, symbol=sjf.symbol(name_node), sql=text,
                        resolution="template" if dynamic else "file", expr=template, in_loop=False, engine_hint="",
                        is_test=is_test_path(sjf.rel) or "/src/test/" in "/" + sjf.rel, known_sink=True)
                    note = f"template {template} of {owner.path}"
                    if not is_own:
                        note += f", rendered with the templates of {name} ({g.path}): the method is inherited from {sname}"
                    s.orm = {"library": "jdbi-stringtemplate", "model_or_table": g.path, "operation": template,
                             "confidence": "high", "notes": note}
                    ctx.out.append(s)
                    n += 1
                if is_own:
                    if n:
                        stats.hit("jdbi-stringtemplate", n, test)
                    else:
                        stats.miss("jdbi-stringtemplate", "template renders to nothing", sjf.rel, line, test)
                elif n and not test:
                    stats.sites["jdbi-stringtemplate"] += n


# ---------------------------------------------------------------------------------- sites found already
JDBI_IMPORT = ("org.jdbi", "org.skife.jdbi")
JPA_IMPORT = ("jakarta.persistence", "javax.persistence", "org.hibernate")
JDO_IMPORT = ("javax.jdo", "org.datanucleus")
ST_IMPORT = ("org.stringtemplate", "org.antlr.stringtemplate")
SQLISH = re.compile(r"^\s*(?:--[^\n]*\n\s*|/\*.*?\*/\s*)*\(?\s*(SELECT|INSERT|UPDATE|DELETE|WITH|CREATE|ALTER|DROP|TRUNCATE|MERGE|CALL|EXPLAIN|SET|LOCK|ANALYZE|VACUUM|REFRESH|COPY|GRANT|COMMENT)\b", re.I | re.S)


def prepare(ctx, sites: list[RawSite], stats) -> set[int]:
    """Before the JPA pass: `createQuery` text in a JDBI file is SQL; in a JDO file it is JDOQL (counted).
    Returns the sites that are not JPQL although the sink rule said so."""
    by_rel = {jf.rel: jf for jf in ctx.repo.files}
    not_jpql: set[int] = set()
    for s in sites:
        if s.language != "java" or s.engine_hint != "jpql":
            continue
        jf = by_rel.get(s.file)
        imports = jf.imports if jf is not None else []
        if any(i.startswith(JPA_IMPORT) for i in imports):
            continue
        if any(i.startswith(JDBI_IMPORT) for i in imports) and (s.sql is None or SQLISH.match(s.sql)):
            if s.sql is not None:
                s.orm = {"id_from": [s.sql, "jpql"]}
            s.engine_hint = ""                      # handle.createQuery(...) of JDBI takes SQL
            not_jpql.add(id(s))
        elif any(i.startswith(JDO_IMPORT) for i in imports):
            stats.seen("jdo", s.is_test)
            stats.miss("jdo", "JDOQL is not translated", s.file, s.line, s.is_test)
            not_jpql.add(id(s))
    return not_jpql


def rewrite_sites(ctx, sites: list[RawSite], stats) -> list[RawSite]:
    by_rel = {jf.rel: jf for jf in ctx.repo.files}
    st_project = any(any(i.startswith(ST_IMPORT) for i in jf.imports) for jf in ctx.repo.files)
    out: list[RawSite] = []
    for s in sites:
        if s.language != "java" or s.sql is None:
            out.append(s)
            continue
        jf = by_rel.get(s.file)
        imports = jf.imports if jf is not None else []
        jdbi = any(i.startswith(JDBI_IMPORT) for i in imports)
        if s.engine_hint in ("jpql", "cypher"):
            out.append(s)
            continue
        defines = jdbi or st_project or any(i.startswith(ST_IMPORT) for i in imports)
        if not has_template_syntax(s.sql, defines) or (not ST_HINT.search(s.sql) and not defines):
            out.append(s)
            continue
        stats.seen("stringtemplate", s.is_test)
        try:
            texts = [t for t in render_sql(s.sql, defines) if t]
        except RecursionError:
            texts = []
        if not texts or texts == [s.sql.strip()]:
            stats.miss("stringtemplate", "template syntax not recognised", s.file, s.line, s.is_test)
            out.append(s)
            continue
        original = s.sql
        for k, text in enumerate(texts):
            if k == 0:
                t = s
            else:
                t = RawSite(**{f: getattr(s, f) for f in s.__dataclass_fields__})
                t.orm = None
            t.sql = text
            if t.resolution in ("literal", "constant") and PLACEHOLDER.search(text):
                t.resolution = "template"
            if k == 0 and not (t.orm and "library" in t.orm):
                t.orm = {"id_from": (s.orm or {}).get("id_from") or [original, s.engine_hint]}
            out.append(t)
        stats.hit("stringtemplate", len(texts), s.is_test)
    return out


MAPPER_XML = re.compile(r"<mapper\s+namespace\s*=")
MAPPER_STMT = re.compile(r"<(select|insert|update|delete)\s+[^>]*\bid\s*=")


def count_mybatis(ctx, stats, files: list[str]) -> None:
    for rel in files:
        if not rel.endswith(".xml") or "apper" not in os.path.basename(rel):
            continue
        text = read_text(ctx.root / rel)
        if text is None or not MAPPER_XML.search(text):
            continue
        test = is_test_path(rel)
        for m in MAPPER_STMT.finditer(text):
            stats.seen("mybatis-xml", test)
            stats.miss("mybatis-xml", "MyBatis XML mapper statements are counted, not linked to mapper methods", rel,
                       text.count("\n", 0, m.start()) + 1, test)


def apply_settings(settings: dict | None) -> None:
    global MARKER_CHARS, TEMPLATE_DEPTH
    settings = settings or {}
    MARKER_CHARS = int(settings.get("orm_template_marker_chars", DEFAULT_MARKER_CHARS))
    TEMPLATE_DEPTH = int(settings.get("orm_template_depth", DEFAULT_TEMPLATE_DEPTH))


def extend(ctx, sites: list[RawSite], stats) -> list[RawSite]:
    sites = rewrite_sites(ctx, sites, stats)
    needs_files = any(
        any(i.startswith(JDBI_IMPORT + ("org.apache.ibatis", "org.mybatis")) or "StringTemplate" in i for i in jf.imports)
        for jf in ctx.repo.files)
    if needs_files:
        from . import list_files
        try:
            files = list_files(ctx.root)
        except Exception:
            files = []
        link_groups(ctx, stats, files)      # MyBatis mapper XML is read by xml_mapper (and linked by orm_mybatis)
    return sites
