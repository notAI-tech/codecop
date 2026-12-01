"""MyBatis and MyBatis-Plus from the Java side: the calls of mapper interfaces, with the statement each one sends.

Called by `orm_java.extend` with every parsed Java file. It

* finds the mapper interfaces: the ones a mapper XML's namespace names, the ones annotated `@Mapper`, and the ones
  that extend MyBatis-Plus `BaseMapper<Entity>`;
* renders `<script>` dynamic SQL in `@Select` / `@Insert` / `@Update` / `@Delete` with the mapper XML engine
  (xml_mapper), one site per variant;
* gives every call of a mapper method (`userMapper.queryByName(name)`) the statement it sends: the mapper XML
  statement with that id, the method's SQL annotation, or, for the methods MyBatis-Plus `BaseMapper` provides
  (`selectById`, `insert`, `selectList(wrapper)` ...), the statement MyBatis-Plus writes from the entity's
  `@TableName` / `@TableId` / `@TableField` mapping and the `QueryWrapper` / `LambdaQueryWrapper` conditions;
* counts what it cannot tell (a `@SelectProvider` method, a generic base mapper, a wrapper built elsewhere) with the
  reason.

Sites: `resolution = "orm"`, orm {library: "mybatis" | "mybatis-plus", model_or_table, operation, confidence,
notes, mechanism}. A wrapper condition decided at run time is a «run-time part»; a condition guarded by a run-time
boolean (`eq(name != null, User::getName, name)`) gives a variant without it and one with it.
"""

from __future__ import annotations

import re

from tree_sitter import Node

from . import xml_mapper
from .base import RawSite, trim

SQL_ANNOS = ("Select", "Insert", "Update", "Delete")
PROVIDER_ANNOS = ("SelectProvider", "InsertProvider", "UpdateProvider", "DeleteProvider")
BASE_MAPPERS = {"BaseMapper", "Mapper", "MPJBaseMapper"}
WRAPPER_TYPES = re.compile(r"\b(?:Lambda)?(?:Query|Update)(?:Chain)?Wrapper\b|\bWrapper\b|\bMPJLambdaWrapper\b")
OPS = {"eq": "=", "ne": "<>", "gt": ">", "ge": ">=", "lt": "<", "le": "<="}
LIKES = {"like": "LIKE", "notLike": "NOT LIKE", "likeLeft": "LIKE", "likeRight": "LIKE", "notLikeLeft": "NOT LIKE",
         "notLikeRight": "NOT LIKE"}


def _txt(node: Node | None) -> str:
    return node.text.decode("utf-8", "replace") if node is not None else ""


def _named(node: Node | None) -> list[Node]:
    return [c for c in node.named_children if c.type not in ("line_comment", "block_comment")] if node is not None else []


def _snake(name: str) -> str:
    s = re.sub(r"(?<=[a-z0-9])([A-Z])", r"_\1", name)
    s = re.sub(r"(?<=[A-Z])([A-Z][a-z])", r"_\1", s)
    return s.lower()


def _mark(text: str) -> str:
    return "«" + trim(" ".join(text.split()), 80).replace("»", ">").replace("«", "<") + "»"


def _string(node: Node | None) -> str | None:
    if node is None or node.type != "string_literal":
        return None
    t = _txt(node)
    if t.startswith('"""'):
        return t[3:-3]
    return t[1:-1].replace('\\"', '"')


# ---- the model ----------------------------------------------------------------------------------------------------
class Entity:
    def __init__(self, name: str, table: str, explicit: bool):
        self.name, self.table, self.explicit = name, table, explicit
        self.columns: list[tuple[str, str]] = []        # (field, column)
        self.id_field, self.id_column = "id", "id"
        self.logic: tuple[str, str, str] | None = None  # (column, live value, deleted value)

    def column(self, field: str) -> str:
        for f, c in self.columns:
            if f == field:
                return c
        return _snake(field)


class Iface:
    def __init__(self, jf, node: Node, fqn: str):
        self.jf, self.node, self.fqn = jf, node, fqn
        self.name = fqn.rsplit(".", 1)[-1]
        self.entity: str = ""          # BaseMapper<Entity>
        self.plus = False
        self.annotated: dict[str, list[str]] = {}       # method -> SQL texts of its annotation sites
        self.methods: set[str] = set()
        self.providers: set[str] = set()


class Pass:
    def __init__(self, ctx, sites: list[RawSite], stats):
        self.ctx, self.sites, self.stats = ctx, sites, stats
        self.mappers: dict[str, list] = {}
        self.ifaces: dict[str, Iface] = {}       # simple name -> interface
        self.entities: dict[str, Entity | None] = {}
        self.engine_hint = ""

    # ---- setup
    def load_xml(self) -> None:
        if not any(any(i.startswith(("org.apache.ibatis", "org.mybatis", "com.baomidou", "tk.mybatis")) for i in jf.imports)
                   for jf in self.ctx.repo.files):
            return
        from . import list_files
        try:
            files = [f for f in list_files(self.ctx.root) if f.endswith(".xml")]
        except Exception:
            files = []
        self.mappers = xml_mapper.load(self.ctx.root, files) if files else {}

    def find_ifaces(self) -> None:
        for jf in self.ctx.repo.files:
            pkg = ""
            for c in jf.root.children:
                if c.type == "package_declaration":
                    pkg = re.sub(r"^package\s+|\s*;\s*$", "", _txt(c)).strip()
            for name, nodes in jf.classes.items():
                for node in nodes:
                    if node.type != "interface_declaration":
                        continue
                    fqn = f"{pkg}.{name}" if pkg else name
                    supers_text = "".join(_txt(c) for c in node.children if c.type in ("extends_interfaces", "super_interfaces"))
                    plus = re.search(r"\b(?:BaseMapper|MPJBaseMapper)\s*<\s*([\w.]+)", supers_text)
                    annotated = "@Mapper" in _txt(next((c for c in node.children if c.type == "modifiers"), None))
                    if fqn not in self.mappers and not plus and not annotated:
                        continue
                    f = Iface(jf, node, fqn)
                    if plus:
                        f.plus, f.entity = True, plus.group(1).rsplit(".", 1)[-1]
                    self._methods(f)
                    self.ifaces.setdefault(name, f)
        # a mapper that extends another mapper interface of the repository inherits its entity
        for f in self.ifaces.values():
            if not f.entity:
                for sup in f.jf.supers(f.node):
                    g = self.ifaces.get(sup)
                    if g is not None and g.entity:
                        f.entity, f.plus = g.entity, g.plus

    def _methods(self, f: Iface) -> None:
        body = f.node.child_by_field_name("body")
        for m in _named(body):
            if m.type != "method_declaration":
                continue
            name = _txt(m.child_by_field_name("name"))
            f.methods.add(name)
            mods = next((c for c in m.children if c.type == "modifiers"), None)
            for a in (mods.children if mods is not None else ()):
                if a.type not in ("annotation", "marker_annotation"):
                    continue
                an = _txt(a.child_by_field_name("name")).split(".")[-1]
                if an in PROVIDER_ANNOS:
                    f.providers.add(name)
                elif an in SQL_ANNOS:
                    lo, hi = m.start_point[0] + 1, m.end_point[0] + 1
                    texts = [s.sql for s in self.sites if s.file == f.jf.rel and lo <= s.line <= hi and s.sql
                             and s.sink.lstrip("@") in SQL_ANNOS]
                    f.annotated.setdefault(name, []).extend(texts)

    # ---- <script> in annotations
    def render_scripts(self) -> list[RawSite]:
        out: list[RawSite] = []
        for s in self.sites:
            if s.language != "java" or not s.sql or s.sink.lstrip("@") not in SQL_ANNOS or "<script>" not in s.sql:
                out.append(s)
                continue
            self.stats.seen("mybatis", s.is_test)
            variants, more, dollar = self.script(s.sql, s.file)
            if not variants:
                self.stats.miss("mybatis", "<script> dynamic SQL that does not render", s.file, s.line, s.is_test)
                out.append(s)
                continue
            original = s.sql
            for k, (sql, cond) in enumerate(variants):
                t = s if k == 0 else RawSite(**{f: getattr(s, f) for f in s.__dataclass_fields__})
                t.sql, t.resolution = sql, "orm"
                notes = [f"variant: {trim(cond, 200)}"] if len(variants) > 1 else []
                if more:
                    notes.append(f"{more} more variants past [discover] max_variants")
                t.orm = {"library": "mybatis", "model_or_table": _table(sql), "operation": s.sink.lstrip("@").lower(),
                         "confidence": "high" if len(variants) == 1 else "medium",
                         "mechanism": "orm_raw_fragment" if dollar else "orm_api"}
                if notes:
                    t.orm["notes"] = "; ".join(notes)
                if k == 0:
                    t.orm["id_from"] = [original, s.engine_hint]
                out.append(t)
            self.stats.hit("mybatis", len(variants), s.is_test)
            # the annotation's texts as the calls of its method see them
            for f in self.ifaces.values():
                if f.jf.rel == s.file:
                    for name, texts in f.annotated.items():
                        if original in texts:
                            f.annotated[name] = [v for v, _ in variants] + [x for x in texts if x != original]
        return out

    def script(self, text: str, rel: str) -> tuple[list, int, bool]:
        body = re.sub(r"^\s*<script>|</script>\s*$", "", text.strip())
        doc = xml_mapper.parse("<script>" + body.replace("&&", "&amp;&amp;") + "</script>")
        if doc is None:
            return [], 0, False
        el = doc.children[0] if doc.children and isinstance(doc.children[0], xml_mapper.El) else None
        if el is None:
            return [], 0, False
        fake = xml_mapper.Mapper(rel, "", el)
        nodes = xml_mapper._inline(el, self.mappers, fake, {})
        return xml_mapper.render_family(nodes)

    # ---- entities
    def entity(self, name: str) -> Entity | None:
        if name in self.entities:
            return self.entities[name]
        self.entities[name] = None
        for jf, node in self.ctx.repo.classes.get(name, ()):
            if node.type not in ("class_declaration", "record_declaration"):
                continue
            e = self._read_entity(jf, node, name)
            self.entities[name] = e
            return e
        return None

    def _read_entity(self, jf, node: Node, name: str) -> Entity:
        table, explicit = _snake(name), False
        for a in _annotations(node):
            an = _txt(a.child_by_field_name("name")).split(".")[-1]
            if an == "TableName":
                v = _anno_value(a, "value")
                if v:
                    table, explicit = v, True
        e = Entity(name, table, explicit)
        body = node.child_by_field_name("body")
        for fd in _named(body):
            if fd.type != "field_declaration":
                continue
            mods = next((c for c in fd.children if c.type == "modifiers"), None)
            mtext = _txt(mods)
            if re.search(r"\bstatic\b|\btransient\b", mtext):
                continue
            col = ""
            skip = is_id = False
            logic = None
            for a in _annotations(fd):
                an = _txt(a.child_by_field_name("name")).split(".")[-1]
                if an == "TableField":
                    if re.search(r"\bexist\s*=\s*false", _txt(a)):
                        skip = True
                    col = _anno_value(a, "value") or col
                elif an == "TableId":
                    is_id = True
                    col = _anno_value(a, "value") or col
                elif an == "TableLogic":
                    logic = (_anno_value(a, "value") or "0", _anno_value(a, "delval") or "1")
            if skip:
                continue
            for d in fd.children:
                if d.type == "variable_declarator":
                    fname = _txt(d.child_by_field_name("name"))
                    c = (col or _snake(fname)).strip("`\"")
                    e.columns.append((fname, c))
                    if is_id:
                        e.id_field, e.id_column = fname, c
                    if logic:
                        e.logic = (c, logic[0], logic[1])
        if not any(f == e.id_field for f, _ in e.columns) and any(f == "id" for f, _ in e.columns):
            e.id_field, e.id_column = "id", e.column("id")
        return e

    # ---- calls
    def receiver(self, jf, obj: Node, call: Node) -> Iface | None:
        from .orm_java import _decl_type, _outer_type
        if obj.type == "identifier":
            name = _txt(obj)
        elif obj.type == "field_access" and _txt(obj.child_by_field_name("object")) == "this":
            name = _txt(obj.child_by_field_name("field"))
        else:
            return None
        t = _outer_type(_decl_type(self.ctx, jf, name, call))
        if t in self.ifaces:
            return self.ifaces[t]
        if t and not re.fullmatch(r"[A-Z][A-Z0-9_]*", t):
            return None                  # a declared type that is not a mapper of the repository
        # undeclared here, or a type variable: a subclass names the mapper in its superclass's type arguments
        cls = jf._enclosing(call, ("class_declaration",))
        sup = next((c for c in cls.children if c.type == "superclass"), None) if cls is not None else None
        hits = [w for w in re.findall(r"\b([A-Z]\w*)\b", _txt(sup)) if w in self.ifaces] if sup is not None else []
        if len(set(hits)) == 1:
            return self.ifaces[hits[0]]
        if t:
            return None
        return self.ifaces.get(name[:1].upper() + name[1:])

    def calls(self) -> None:
        from .orm_java import _is_test
        if not self.ifaces:
            return
        names = set()
        for f in self.ifaces.values():
            names |= f.methods
            if f.plus:
                names |= PLUS_METHODS
        for jf in self.ctx.repo.files:
            test = _is_test(jf.rel)
            for call in jf.calls:
                mname = _txt(call.child_by_field_name("name"))
                if mname not in names:
                    continue
                obj = call.child_by_field_name("object")
                if obj is None:
                    continue
                f = self.receiver(jf, obj, call)
                if f is None:
                    continue
                if f.node.start_byte <= call.start_byte < f.node.end_byte and f.jf is jf:
                    continue
                self.stats.seen("mybatis", test)
                n, why = self.call_site(jf, call, f, mname, test)
                if n:
                    self.stats.hit("mybatis", n, test)
                else:
                    self.stats.miss("mybatis", why, jf.rel, call.start_point[0] + 1, test)

    def call_site(self, jf, call: Node, f: Iface, mname: str, test: bool) -> tuple[int, str]:
        sink = f"{_txt(call.child_by_field_name('object'))}.{mname}"
        stmts = [s for m in self.mappers.get(f.fqn, ()) for s in m.by_id.get(mname, ())]
        if not stmts:     # a namespace that is not the interface's own: matched by simple name when unique
            alt = [s for ns, ms in self.mappers.items() if ns.rsplit(".", 1)[-1] == f.name for m in ms for s in m.by_id.get(mname, ())]
            if len({s.mapper.namespace for s in alt}) == 1:
                stmts = alt
        if stmts:
            n = 0
            for s in stmts:
                for sql, cond in s.variants:
                    notes = [f"statement {s.mapper.rel}:{s.line}"] + xml_mapper.notes(s, cond, len(s.variants))
                    self.add(jf, call, sink, sql, "mybatis", s.table or s.model, s.op,
                             "high" if len(s.variants) == 1 and not s.dollar else "medium", notes, xml_mapper.mechanism(s),
                             xml_mapper.engine_of(s.database_id))
                    n += 1
            return n, "mapper statement renders to no complete SQL"
        if mname in f.annotated and f.annotated[mname]:
            texts = f.annotated[mname]
            for sql in texts:
                notes = ["statement in the method's annotation"] + ([f"one of {len(texts)} variants"] if len(texts) > 1 else [])
                self.add(jf, call, sink, sql, "mybatis", _table(sql) or f.entity, _op(sql), "high" if len(texts) == 1 else "medium",
                         notes, "orm_api")
            return len(texts), ""
        if mname in f.providers:
            return 0, "@SelectProvider / @InsertProvider ...: the SQL is built by a provider class at run time"
        if f.plus and mname in PLUS_METHODS and mname not in f.methods:
            e = self.entity(f.entity) if f.entity else None
            if e is None:
                return 0, "BaseMapper entity class not found in the repository"
            return self.plus_call(jf, call, sink, e, mname)
        if mname in f.methods:
            return 0, "mapper method with no statement (no XML statement or SQL annotation found)"
        return 0, "generic or unknown mapper method"

    def add(self, jf, call: Node, sink: str, sql: str, library: str, table: str, op: str, confidence: str,
            notes: list[str], mechanism: str, engine: str = "") -> None:
        s = self.ctx.site(jf, call, sql, library, table, op, confidence, notes, sink=sink,
                          line_node=call.child_by_field_name("name"))
        s.orm["mechanism"] = "orm_api_in_loop" if s.in_loop and mechanism == "orm_api" else mechanism
        s.engine_hint = engine

    # ---- MyBatis-Plus
    def plus_call(self, jf, call: Node, sink: str, e: Entity, mname: str) -> tuple[int, str]:
        args = _named(call.child_by_field_name("arguments"))
        cols = ", ".join(c for _, c in e.columns) or "*"
        t, idc = e.table, e.id_column
        live = f" AND {e.logic[0]} = {e.logic[1]}" if e.logic else ""
        notes = [] if e.explicit else [f"table {t} from the class name (no @TableName)"]
        conf = "high" if e.explicit else "medium"
        a0 = _txt(args[0]) if args else ""

        def emit(sqls: list[tuple[str, str]], op: str, extra: list[str] = ()) -> tuple[int, str]:
            for sql, cond in sqls:
                ns = notes + list(extra) + ([f"variant: {cond}"] if len(sqls) > 1 else [])
                self.add(jf, call, sink, sql, "mybatis-plus", t, op, conf if len(sqls) == 1 else "medium", ns, "orm_api")
            return len(sqls), ""

        if mname in ("selectById",):
            return emit([(f"SELECT {cols} FROM {t} WHERE {idc} = {_mark(a0)}{live}", "")], "select")
        if mname in ("selectBatchIds", "selectByIds"):
            return emit([(f"SELECT {cols} FROM {t} WHERE {idc} IN ({_mark(a0)}){live}", "")], "select")
        if mname in ("deleteById", "deleteBatchIds", "deleteByIds"):
            where = f"{idc} = {_mark(a0)}" if mname == "deleteById" else f"{idc} IN ({_mark(a0)})"
            if e.logic:
                return emit([(f"UPDATE {t} SET {e.logic[0]} = {e.logic[2]} WHERE {where}{live}", "")], "update", ["logical delete (@TableLogic)"])
            return emit([(f"DELETE FROM {t} WHERE {where}", "")], "delete")
        if mname == "insert":
            fields = [(f, c) for f, c in e.columns]
            if not fields:
                return 0, "entity with no mapped fields"
            return emit([(f"INSERT INTO {t} ({', '.join(c for _, c in fields)}) VALUES ("
                          + ", ".join(_mark(f"{a0}.{f}") for f, _ in fields) + ")", "")], "insert",
                         ["MyBatis-Plus leaves out the fields that are null at run time"])
        if mname == "updateById":
            fields = [(f, c) for f, c in e.columns if f != e.id_field]
            if not fields:
                return 0, "entity with no mapped fields"
            return emit([(f"UPDATE {t} SET " + ", ".join(f"{c} = {_mark(f'{a0}.{f}')}" for f, c in fields)
                          + f" WHERE {idc} = {_mark(a0 + '.' + e.id_field)}{live}", "")], "update",
                        ["MyBatis-Plus sets only the fields that are not null at run time"])
        # the wrapper methods
        wi = {"selectList": 0, "selectOne": 0, "selectCount": 0, "selectMaps": 0, "selectObjs": 0, "exists": 0,
              "delete": 0, "selectPage": 1, "selectMapsPage": 1, "update": 1}.get(mname)
        if wi is None:
            return 0, f"BaseMapper.{mname} is not translated"
        w = args[wi] if wi < len(args) else None
        cond = self.wrapper(jf, w, call, e) if w is not None and _txt(w) != "null" else Cond()
        if cond is None:
            return 0, "wrapper built outside this method (or of a form not read): its conditions are not known"
        out: list[tuple[str, str]] = []
        for preds, label in cond.variants():
            where = " AND ".join(preds + ([f"{e.logic[0]} = {e.logic[1]}"] if e.logic else []))
            wsql = f" WHERE {where}" if where else ""
            tail = (" " + cond.tail) if cond.tail else ""
            order = f" ORDER BY {', '.join(cond.order)}" if cond.order else ""
            group = f" GROUP BY {', '.join(cond.group)}" if cond.group else ""
            select = ", ".join(cond.select) if cond.select else cols
            if mname == "selectCount":
                sql = f"SELECT COUNT(*) FROM {t}{wsql}"
            elif mname == "exists":
                sql = f"SELECT COUNT(*) FROM {t}{wsql}"
            elif mname == "delete":
                sql = (f"UPDATE {t} SET {e.logic[0]} = {e.logic[2]}{wsql}" if e.logic else f"DELETE FROM {t}{wsql}")
            elif mname == "update":
                sets = cond.sets or [f"{c} = {_mark(_txt(args[0]) + '.' + f)}" for f, c in e.columns if f != e.id_field]
                if not sets:
                    return 0, "update with nothing to set"
                sql = f"UPDATE {t} SET {', '.join(sets)}{wsql}"
            else:
                sql = f"SELECT {select} FROM {t}{wsql}{group}{order}{tail}"
                if mname in ("selectPage", "selectMapsPage"):
                    sql += f" LIMIT {_mark(a0 + '.size')} OFFSET {_mark(a0 + '.offset')}"
            out.append((sql, label))
        op = "delete" if mname == "delete" and not e.logic else ("update" if mname in ("update", "delete") else "select")
        return emit(out, op, cond.notes)

    def wrapper(self, jf, w: Node, at: Node, e: Entity) -> "Cond | None":
        chain = _chain(w)
        if chain is None:
            return None
        head, calls = chain
        cond = Cond()
        if head.type == "identifier":
            got = self._var_calls(jf, _txt(head), at)
            if got is None:
                return None
            for c, conditional in got:
                if not cond.add(c, e, conditional):
                    return None
        elif not _is_wrapper_start(head):
            return None
        for c in calls:
            if not cond.add(c, e, False):
                return None
        return cond

    def _var_calls(self, jf, name: str, at: Node) -> list[tuple[Node, bool]] | None:
        """The wrapper calls made on a local variable before `at`: its initializer's chain, then `name.eq(...)`
        statements of the same method (marked conditional when under an if / loop / switch the call is not in)."""
        method = jf._enclosing(at, ("method_declaration", "constructor_declaration", "lambda_expression"))
        if method is None:
            return None
        decl = None
        for n in _walk(method):
            if n.start_byte >= at.start_byte:
                break
            if n.type == "variable_declarator" and _txt(n.child_by_field_name("name")) == name:
                decl = n
        if decl is None:
            return None
        init = decl.child_by_field_name("value")
        ch = _chain(init) if init is not None else None
        if ch is None or not _is_wrapper_start(ch[0]):
            return None
        out = [(c, False) for c in ch[1]]
        for n in _walk(method):
            if n.start_byte <= decl.end_byte:
                continue
            if n.start_byte >= at.start_byte:
                break
            if n.type == "expression_statement" and n.named_children:
                x = n.named_children[0]
                if x.type == "assignment_expression":
                    x = x.child_by_field_name("right")
                ch2 = _chain(x)
                if ch2 is not None and ch2[0].type == "identifier" and _txt(ch2[0]) == name and ch2[1]:
                    conditional = _guarded(n, at)
                    out.extend((c, conditional) for c in ch2[1])
            elif n.type == "argument_list" and any(_txt(a) == name for a in n.named_children) and n.parent is not None \
                    and n.parent.start_byte < at.start_byte and n.parent is not at:
                return None     # handed to another method, which may add conditions
        return out


PLUS_METHODS = {"selectById", "selectBatchIds", "selectByIds", "selectList", "selectOne", "selectCount", "selectMaps",
                "selectObjs", "selectPage", "selectMapsPage", "exists", "insert", "updateById", "update", "deleteById",
                "deleteBatchIds", "deleteByIds", "delete"}


class Cond:
    def __init__(self):
        self.preds: list[tuple[str, bool, str]] = []    # (predicate, conditional, condition text)
        self.order: list[str] = []
        self.group: list[str] = []
        self.select: list[str] = []
        self.sets: list[str] = []
        self.tail = ""
        self.notes: list[str] = []

    def variants(self) -> list[tuple[list[str], str]]:
        sure = [p for p, c, _ in self.preds if not c]
        maybe = [(p, why) for p, c, why in self.preds if c]
        if not maybe:
            return [(sure, "")]
        out = [(sure, "every guarded condition false"), (sure + [p for p, _ in maybe], "every guarded condition true")]
        return out

    def add(self, call: Node, e: Entity, conditional: bool) -> bool:
        name = _txt(call.child_by_field_name("name"))
        args = _named(call.child_by_field_name("arguments"))
        guard = ""
        if name in ("lambda", "getWrapper", "func"):
            return True
        if args and name not in ("select", "last", "apply", "orderByAsc", "orderByDesc", "groupBy", "in", "notIn") \
                and args[0].type in ("binary_expression", "true", "false", "method_invocation", "unary_expression", "identifier") \
                and len(args) >= (2 if name in ("isNull", "isNotNull") else 3) and not _is_col(args[0]):
            guard, args = _txt(args[0]), args[1:]
            if guard == "true":
                guard = ""
            elif guard == "false":
                return True
        elif name in ("orderBy",) and len(args) >= 3:
            guard, args = _txt(args[0]), args[1:]
        cond = conditional or bool(guard)
        why = guard or "an if around the call"

        def col(n: Node) -> str | None:
            return _column(n, e)

        if name in OPS and len(args) == 2:
            c = col(args[0])
            if c is None:
                return False
            self.preds.append((f"{c} {OPS[name]} {_value(args[1])}", cond, why))
        elif name in LIKES and len(args) == 2:
            c = col(args[0])
            if c is None:
                return False
            self.preds.append((f"{c} {LIKES[name]} {_value(args[1])}", cond, why))
        elif name in ("in", "notIn") and len(args) >= 2:
            if len(args) == 3:
                guard, args = _txt(args[0]), args[1:]
                cond, why = True, guard
            c = col(args[0])
            if c is None:
                return False
            vals = args[1:]
            inside = _value(vals[0]) if len(vals) == 1 else ", ".join(_value(v) for v in vals)
            self.preds.append((f"{c} {'IN' if name == 'in' else 'NOT IN'} ({inside})", cond, why))
        elif name in ("isNull", "isNotNull") and len(args) == 1:
            c = col(args[0])
            if c is None:
                return False
            self.preds.append((f"{c} IS {'NULL' if name == 'isNull' else 'NOT NULL'}", cond, why))
        elif name in ("between", "notBetween") and len(args) == 3:
            c = col(args[0])
            if c is None:
                return False
            self.preds.append((f"{c} {'BETWEEN' if name == 'between' else 'NOT BETWEEN'} {_value(args[1])} AND {_value(args[2])}", cond, why))
        elif name in ("orderByAsc", "orderByDesc", "orderBy"):
            asc = name == "orderByAsc"
            if name == "orderBy":
                asc_node, args = args[0], args[1:]
                asc = _txt(asc_node) == "true"
            cs = [col(a) for a in args]
            if any(c is None for c in cs):
                return False
            if cond:
                self.notes.append(f"order by {', '.join(cs)} only when {why}")
            self.order.extend(f"{c} {'ASC' if asc else 'DESC'}" for c in cs)
        elif name == "groupBy":
            cs = [col(a) for a in args]
            if any(c is None for c in cs):
                return False
            self.group.extend(cs)
        elif name == "select":
            cs = [col(a) for a in args if a.type != "class_literal"]
            if not cs or any(c is None for c in cs):
                return False
            self.select.extend(cs)
        elif name == "set" and len(args) == 2:
            c = col(args[0])
            if c is None:
                return False
            self.sets.append(f"{c} = {_value(args[1])}")
        elif name == "last" and len(args) == 1:
            s = _string(args[0])
            self.tail = s if s is not None else _mark(_txt(args[0]))
        elif name == "apply" and args:
            s = _string(args[0])
            if s is None:
                return False
            self.preds.append((re.sub(r"\{\d+\}", lambda m: "«" + m.group(0)[1:-1] + "»", s), cond, why))
        elif name in ("and", "or", "nested", "not", "exists", "notExists", "inSql", "notInSql", "having") and args:
            self.preds.append((_mark(name + "(...)"), cond, why))
            self.notes.append(f".{name}(...) is a run-time part")
        else:
            return False
        return True


def _is_col(n: Node) -> bool:
    return n.type == "method_reference" or n.type == "string_literal"


def _column(n: Node, e: Entity) -> str | None:
    if n.type == "method_reference":
        t = _txt(n)
        m = re.search(r"::\s*(?:get|is)?(\w+)$", t)
        if not m:
            return None
        field = m.group(1)[:1].lower() + m.group(1)[1:]
        return e.column(field)
    s = _string(n)
    if s is not None and re.fullmatch(r"[\w.`\"]+", s):
        return s
    if n.type in ("identifier", "field_access") and re.search(r"[A-Z_]{3,}$", _txt(n)):
        return _mark(_txt(n))
    return None


def _value(n: Node) -> str:
    t = n.type
    if t == "string_literal":
        s = _string(n) or ""
        return "'" + s.replace("'", "''") + "'"
    if t in ("decimal_integer_literal", "decimal_floating_point_literal"):
        return _txt(n).rstrip("lLfFdD")
    if t in ("true", "false", "null_literal"):
        return {"true": "TRUE", "false": "FALSE", "null_literal": "NULL"}[t]
    return _mark(_txt(n))


def _chain(node: Node | None) -> tuple[Node, list[Node]] | None:
    """`a.b(..).c(..)` -> (head `a`, [b-call, c-call]); `new X<>().b()` -> (the creation, [b-call])."""
    calls: list[Node] = []
    while node is not None and node.type == "method_invocation":
        calls.append(node)
        node = node.child_by_field_name("object")
    if node is None:
        if calls:      # `Wrappers.lambdaQuery()` written without an object is not a chain we read
            return None
        return None
    calls.reverse()
    # `Wrappers.<E>lambdaQuery()` / `Wrappers.query()`: the first call starts the wrapper
    if node.type == "identifier" and _txt(node) in ("Wrappers", "new_QueryWrapper") and calls:
        return calls[0], calls[1:]
    return node, calls


def _is_wrapper_start(n: Node) -> bool:
    if n.type == "object_creation_expression":
        return bool(WRAPPER_TYPES.search(_txt(n.child_by_field_name("type"))))
    if n.type == "method_invocation":
        return _txt(n.child_by_field_name("object")) == "Wrappers" and not _named(n.child_by_field_name("arguments")) \
            or (_txt(n.child_by_field_name("object")) == "Wrappers" and all(a.type == "class_literal" for a in _named(n.child_by_field_name("arguments"))))
    return False


def _guarded(stmt: Node, at: Node) -> bool:
    n = stmt.parent
    while n is not None:
        if n.type in ("if_statement", "for_statement", "enhanced_for_statement", "while_statement", "switch_expression",
                      "switch_block_statement_group", "catch_clause", "ternary_expression", "lambda_expression"):
            return not (n.start_byte <= at.start_byte < n.end_byte)
        if n.type in ("method_declaration", "constructor_declaration"):
            return False
        n = n.parent
    return False


def _walk(node: Node):
    from .base import walk_tree
    yield node
    yield from walk_tree(node)


def _annotations(node: Node) -> list[Node]:
    mods = next((c for c in node.children if c.type == "modifiers"), None)
    return [a for a in (mods.children if mods is not None else ()) if a.type in ("annotation", "marker_annotation")]


def _anno_value(a: Node, key: str) -> str:
    for x in _named(a.child_by_field_name("arguments")):
        if x.type == "element_value_pair":
            if _txt(x.child_by_field_name("key")) == key:
                return _string(x.child_by_field_name("value")) or ""
        elif key == "value":
            return _string(x) or ""
    return ""


def _table(sql: str) -> str:
    m = re.search(r"(?is)\b(?:from|into|update)\s+([`\"\w.]+)", sql)
    return m.group(1).strip("`\"") if m else ""


def _op(sql: str) -> str:
    m = re.match(r"\s*(\w+)", sql)
    return m.group(1).lower() if m else ""


def extend(ctx, sites: list[RawSite], stats) -> list[RawSite]:
    import os
    p = Pass(ctx, sites, stats)
    try:
        p.load_xml()
        p.find_ifaces()
        if not p.ifaces and not p.mappers:
            return sites
        sites = p.render_scripts()
        p.sites = sites
        p.calls()
    except Exception:          # one odd mapper must not stop the inventory
        if os.environ.get("CODECOP_ORM_DEBUG"):
            raise
    return sites
