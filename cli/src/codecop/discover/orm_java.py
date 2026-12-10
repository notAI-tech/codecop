"""Java database access that goes through an ORM or a query builder instead of a SQL string.

Called once by `java.extract` with every parsed file and the sites found so far. It

* reads the JPA mapping (orm_jpa.Model) and hands the tables to discovery,
* rewrites every JPQL / HQL site (`@Query`, `@NamedQuery`, `createQuery`) as SQL over the mapped tables,
* adds sites for Spring Data derived query methods, the repository's inherited methods (`findById`, `save`,
  ...), `EntityManager.find / persist / merge / remove`, eager associations, and lazy associations read inside
  a loop (the JPA N+1),
* counts what it does not translate (Criteria API, Specifications, JDO) with the reason,
* and runs the jOOQ, QueryDSL and JDBI / StringTemplate / MyBatis extractors (orm_jooq, orm_querydsl, orm_jdbi).

A synthesised site has `resolution = "orm"` and an `orm` object {library, model_or_table, operation,
confidence, notes}. Nothing is invented: when the entity, table or operation is not certain the call is counted.
"""

from __future__ import annotations

import re
from pathlib import Path

from tree_sitter import Node

from . import orm_jpa
from .base import PLACEHOLDER, RawSite, is_test_path, trim
from .orm_jpa import Attr, Entity, Model, Untranslatable
from .orm_stats import Stats

STATS = Stats()
TABLES: list = []

# The most extra statements one call site gets for eager associations. A setting: `[discover] orm_max_eager`.
DEFAULT_MAX_EAGER = 16
MAX_EAGER = DEFAULT_MAX_EAGER
# How many lazy-association reads inside loops are reported per method. A setting: `[discover] orm_max_lazy_per_method`.
DEFAULT_MAX_LAZY = 50
MAX_LAZY = DEFAULT_MAX_LAZY

MAPPING_ANNOS = {"Column", "Id", "EmbeddedId", "Embedded", "JoinColumn", "JoinColumns", "ManyToOne", "OneToOne", "OneToMany",
                 "ManyToMany", "ElementCollection", "Transient", "Version", "Basic", "Enumerated", "Lob", "Temporal",
                 "Convert", "JoinTable", "CollectionTable", "Formula", "MapsId", "GeneratedValue", "MapKeyColumn"}
REPO_BASES = {"JpaRepository", "CrudRepository", "PagingAndSortingRepository", "ListCrudRepository",
              "ListPagingAndSortingRepository", "Repository", "JpaSpecificationExecutor", "QuerydslPredicateExecutor",
              "ReactiveCrudRepository", "R2dbcRepository", "ReactiveSortingRepository", "RevisionRepository",
              "JpaRepositoryImplementation", "PanacheRepository", "PanacheRepositoryBase"}
NOT_SQL_REPOS = re.compile(r"\b(Mongo|Cassandra|Elasticsearch|Redis|Neo4j|Couchbase|Solr|Ldap|KeyValue|DynamoDB|Cosmos)\w*Repository\b")
PAGING_TYPES = ("Pageable", "PageRequest")
TEST_FILE = re.compile(r"(^|/)src/(test|it|integration-?test)/|(Test|Tests|IT|TestCase)\.java$")


def _txt(node: Node | None) -> str:
    return node.text.decode("utf-8", "replace") if node is not None else ""


def _named(node: Node | None) -> list[Node]:
    return [c for c in node.named_children if c.type not in ("line_comment", "block_comment")] if node is not None else []


def _is_test(rel: str) -> bool:
    return is_test_path(rel) or bool(TEST_FILE.search(rel))


def _annos(node: Node) -> dict[str, list[dict[str, Node]]]:
    """Annotations on a declaration: name -> one {element -> value node} per use ("value" for the single element)."""
    out: dict[str, list[dict[str, Node]]] = {}
    mods = next((c for c in node.children if c.type == "modifiers"), None)
    if mods is None:
        return out
    for a in mods.children:
        if a.type in ("annotation", "marker_annotation"):
            out.setdefault(_txt(a.child_by_field_name("name")).split(".")[-1], []).append(_anno_args(a))
    return out


def _anno_args(a: Node) -> dict[str, Node]:
    args: dict[str, Node] = {}
    for x in _named(a.child_by_field_name("arguments")):
        if x.type == "element_value_pair":
            key, value = x.child_by_field_name("key"), x.child_by_field_name("value")
            if key is not None and value is not None:
                args[_txt(key)] = value
        else:
            args["value"] = x
    return args


def _items(node: Node | None) -> list[Node]:
    if node is None:
        return []
    if node.type == "element_value_array_initializer":
        return _named(node)
    return [node]


def _modifiers(node: Node) -> str:
    mods = next((c for c in node.children if c.type == "modifiers"), None)
    return " ".join(_txt(c) for c in mods.children if c.type not in ("annotation", "marker_annotation")) if mods is not None else ""


def _simple_type(text: str) -> str:
    """`java.util.List<org.x.Foo>` -> Foo (the element type of a collection, the value type of a map)."""
    text = text.strip()
    m = re.search(r"<(.*)>\s*$", text, re.S)
    if m:
        inner = m.group(1)
        depth, last, start = 0, inner, 0
        for i, c in enumerate(inner):
            if c == "<":
                depth += 1
            elif c == ">":
                depth -= 1
            elif c == "," and depth == 0:
                start = i + 1
        return _simple_type(inner[start:])
    return re.sub(r"\[\]$", "", text.split(".")[-1].strip()).strip("? ").replace("extends ", "").strip()


def _outer_type(text: str) -> str:
    return re.sub(r"<.*", "", text, flags=re.S).split(".")[-1].strip()


def _decap(name: str) -> str:
    if len(name) > 1 and name[0].isupper() and name[1].isupper():
        return name
    return name[:1].lower() + name[1:]


class Ctx:
    """Everything the Java ORM passes share: the parsed files, the mapping, the counters."""

    def __init__(self, root: Path, repo, rules):
        self.root = root
        self.repo = repo
        self.rules = rules
        self.model = Model()
        self.repos: dict[str, tuple[Entity, object, Node]] = {}     # repository interface -> (entity, file, node)
        self.repo_misses: dict[str, str] = {}                       # repository interface -> why its entity is unknown
        self.out: list[RawSite] = []

    # ---- values in annotations ------------------------------------------------------------------
    def sval(self, jf, node: Node | None) -> str:
        if node is None:
            return ""
        try:
            r = jf.resolve(node, None, 0)
        except Exception:
            r = None
        if r is None or r.dynamic or PLACEHOLDER.search(r.text):
            return ""
        return r.text

    def site(self, jf, node: Node, sql: str, library: str, table: str, operation: str, confidence: str,
             notes: list[str] | str = "", sink: str = "", line_node: Node | None = None, in_loop: bool | None = None,
             symbol: str | None = None, expr: str | None = None) -> RawSite:
        notes_text = "; ".join(notes) if isinstance(notes, list) else notes
        orm = {"library": library, "model_or_table": table, "operation": operation, "confidence": confidence}
        if notes_text:
            orm["notes"] = notes_text
        ln = line_node or node
        s = RawSite(
            file=jf.rel, line=ln.start_point[0] + 1, end_line=node.end_point[0] + 1, language="java", kind="call",
            sink=trim(sink, 80), symbol=jf.symbol(ln) if symbol is None else symbol, sql=sql, resolution="orm",
            expr=trim(_txt(node) if expr is None else expr), in_loop=jf.in_loop(node) if in_loop is None else in_loop,
            engine_hint="", is_test=_is_test(jf.rel), known_sink=True)
        s.orm = orm
        self.out.append(s)
        return s


# ------------------------------------------------------------------------------------------ the mapping
def _join_col_names(ctx: Ctx, jf, nodes: list[Node]) -> list[str]:
    out = []
    for n in nodes:
        if n.type in ("annotation", "marker_annotation"):
            name = ctx.sval(jf, _anno_args(n).get("name"))
            if name:
                out.append(ctx.model.name(name, True))
    return out


def _read_attr(ctx: Ctx, jf, name: str, jtype: str, an: dict[str, list[dict[str, Node]]], line: int) -> Attr | None:
    m = ctx.model
    if "Transient" in an:
        return None
    a = Attr(name=name, type=_simple_type(jtype), java_type=jtype, line=line)
    col = an.get("Column", [{}])[0]
    cname = ctx.sval(jf, col.get("name"))
    if cname:
        a.column, a.explicit = m.name(cname, True), True
    if _txt(col.get("unique")) == "true":
        a.unique = True
    rel = next((r for r in ("ManyToOne", "OneToOne", "OneToMany", "ManyToMany") if r in an), "")
    if rel:
        args = an[rel][0]
        a.relation = rel
        a.kind = "to_one" if rel in ("ManyToOne", "OneToOne") else "to_many"
        a.mapped_by = ctx.sval(jf, args.get("mappedBy"))
        fetch = _txt(args.get("fetch")).rsplit(".", 1)[-1]
        a.fetch = fetch.lower() if fetch in ("LAZY", "EAGER") else ("eager" if a.kind == "to_one" else "lazy")
        target = _txt(args.get("targetEntity"))
        if target.endswith(".class"):
            a.type = target[:-6].split(".")[-1]
        jcs = [x for use in an.get("JoinColumn", []) for x in [use]]
        if jcs:
            jname = ctx.sval(jf, jcs[0].get("name"))
            if jname:
                if a.kind == "to_one":
                    a.column, a.explicit = m.name(jname, True), True
                else:
                    a.join_columns = [m.name(jname, True)]
        elif a.kind == "to_one" and not a.column:
            a.explicit = False
        if "JoinTable" in an:
            jt = an["JoinTable"][0]
            a.join_table = m.name(ctx.sval(jf, jt.get("name")), True) if ctx.sval(jf, jt.get("name")) else ""
            a.join_columns = _join_col_names(ctx, jf, _items(jt.get("joinColumns")))
            a.inverse_columns = _join_col_names(ctx, jf, _items(jt.get("inverseJoinColumns")))
    elif "ElementCollection" in an:
        a.kind = "elements"
        fetch = _txt(an["ElementCollection"][0].get("fetch")).rsplit(".", 1)[-1]
        a.fetch = fetch.lower() if fetch in ("LAZY", "EAGER") else "lazy"
        if "MapKeyColumn" in an:
            a.key_column = m.name(ctx.sval(jf, an["MapKeyColumn"][0].get("name")) or "", True)
        if "CollectionTable" in an:
            ct = an["CollectionTable"][0]
            a.join_table = m.name(ctx.sval(jf, ct.get("name")), True) if ctx.sval(jf, ct.get("name")) else ""
            a.join_columns = _join_col_names(ctx, jf, _items(ct.get("joinColumns")))
    elif "EmbeddedId" in an:
        a.kind = "embedded_id"
    elif "Embedded" in an:
        a.kind = "embedded"
    elif "Formula" in an:
        a.kind = "formula"
    elif "Id" in an:
        a.kind = "id"
    if "Id" in an and a.kind == "to_one":
        a.id_part = True          # a derived identity: the foreign key is part of the key
    if "BatchSize" in an:
        try:
            a.batch_size = int(_txt(an["BatchSize"][0].get("size") or an["BatchSize"][0].get("value")) or 0)
        except ValueError:
            a.batch_size = 0
    for use in an.get("AttributeOverride", []) + [
            _anno_args(x) for o in an.get("AttributeOverrides", []) for x in _items(o.get("value")) if x.type == "annotation"]:
        oname = ctx.sval(jf, use.get("name"))
        ocol = use.get("column")
        if oname and ocol is not None and ocol.type == "annotation":
            cn = ctx.sval(jf, _anno_args(ocol).get("name"))
            if cn:
                a.overrides[oname] = m.name(cn, True)
    return a


def _read_class(ctx: Ctx, jf, cls: Node) -> Entity | None:
    an = _annos(cls)
    kind = "entity" if "Entity" in an else "mapped" if "MappedSuperclass" in an else "embeddable" if "Embeddable" in an else ""
    name_node = cls.child_by_field_name("name")
    if name_node is None:
        return None
    cname = _txt(name_node)
    supers = [s for s in jf.supers(cls)]
    ctx.model.supers.setdefault(cname, supers)
    if not kind and "Table" in an and any("springframework.data" in i for i in jf.imports):
        kind = "entity"                 # Spring Data JDBC / R2DBC: @Table without @Entity
    if not kind:
        return None
    m = ctx.model
    e = Entity(cls=cname, name=cname, kind=kind, supers=supers, file=jf.rel, line=cls.start_point[0] + 1)
    if "Entity" in an:
        e.name = ctx.sval(jf, an["Entity"][0].get("name")) or cname
    table = an.get("Table", [{}])[0]
    tname = ctx.sval(jf, table.get("name") or table.get("value"))
    if tname:
        schema = ctx.sval(jf, table.get("schema"))
        e.table, e.table_explicit = (schema + "." if schema else "") + m.name(tname, True), True
    elif "Table" in an and (table.get("name") is not None):
        e.table = ""                    # a name that could not be resolved: the entity is unusable
        e.kind = "unresolved"
    if "Inheritance" in an:
        e.inheritance = _txt(an["Inheritance"][0].get("strategy")).rsplit(".", 1)[-1] or "SINGLE_TABLE"
    for ix in _items(table.get("indexes")):
        if ix.type == "annotation":
            args = _anno_args(ix)
            cols = [c.strip().split()[0] for c in ctx.sval(jf, args.get("columnList")).split(",") if c.strip()]
            if cols:
                e.indexes.append({"name": ctx.sval(jf, args.get("name")), "columns": [m.name(c, True) for c in cols],
                                  "unique": _txt(args.get("unique")) == "true"})
    for uc in _items(table.get("uniqueConstraints")):
        if uc.type == "annotation":
            args = _anno_args(uc)
            cols = [ctx.sval(jf, c) for c in _items(args.get("columnNames"))]
            if cols and all(cols):
                e.indexes.append({"name": ctx.sval(jf, args.get("name")), "columns": [m.name(c, True) for c in cols], "unique": True})
    body = cls.child_by_field_name("body")
    members = _named(body)
    fields: list[tuple[str, str, dict, int]] = []
    getters: list[tuple[str, str, dict, int]] = []
    for mem in members:
        if mem.type == "field_declaration":
            mods = _modifiers(mem)
            if re.search(r"\b(static|transient)\b", mods):
                continue
            ftype = _txt(mem.child_by_field_name("type"))
            fan = _annos(mem)
            for d in mem.named_children:
                if d.type == "variable_declarator" and d.child_by_field_name("name") is not None:
                    fields.append((_txt(d.child_by_field_name("name")), ftype, fan, mem.start_point[0] + 1))
        elif mem.type == "method_declaration":
            nm = _txt(mem.child_by_field_name("name"))
            g = re.match(r"^(?:get|is)([A-Z]\w*)$", nm)
            if g and not _named(mem.child_by_field_name("parameters")) and "static" not in _modifiers(mem):
                getters.append((_decap(g.group(1)), _txt(mem.child_by_field_name("type")), _annos(mem), mem.start_point[0] + 1))
    field_mapped = any(set(fan) & MAPPING_ANNOS for _, _, fan, _ in fields)
    getter_mapped = any(set(gan) & MAPPING_ANNOS for _, _, gan, _ in getters)
    source = getters if getter_mapped and not field_mapped else fields
    for aname, jtype, aan, line in source:
        a = _read_attr(ctx, jf, aname, jtype, aan, line)
        if a is not None:
            e.attrs[aname] = a
    if getter_mapped and field_mapped:            # mixed access: an annotated getter still defines its property
        for aname, jtype, aan, line in getters:
            if set(aan) & MAPPING_ANNOS and aname not in e.attrs:
                a = _read_attr(ctx, jf, aname, jtype, aan, line)
                if a is not None:
                    e.attrs[aname] = a
    return e


_MODULE = re.compile(r"^(.*?)(?:^|/)src/")


def _module(rel: str) -> str:
    """The build module a file belongs to: the path before its `src/` directory."""
    m = _MODULE.match(rel)
    return m.group(1) if m else rel.rsplit("/", 1)[0] if "/" in rel else ""


def _snake_closure(m: Model, e: Entity) -> None:
    """Spring Boot naming for an entity, the mapped classes it inherits from and the embeddables it uses."""
    for anc in m.chain(e):
        m.make_snake(anc)
        for a in anc.attrs.values():
            emb = m.entities.get(a.type)
            if a.kind in ("embedded", "embedded_id", "elements") and emb is not None and emb.kind == "embeddable":
                m.make_snake(emb)


def build_model(ctx: Ctx) -> None:
    m = ctx.model
    m.snake = False
    ctx.spring_modules = {_module(jf.rel) for jf in ctx.repo.files
                          if any(i.startswith(("org.springframework.boot", "org.springframework.data")) for i in jf.imports)}

    def constant(path: str):
        cls, name = path.split(".")[-2], path.split(".")[-1]
        owners = ctx.repo.classes.get(cls, ())
        if not owners:
            return None
        if any(node.type == "enum_declaration" for _jf, node in owners):
            return "enum"
        try:
            r = ctx.repo.field(cls, name)
        except Exception:
            r = None
        return ("value", r.text) if r is not None and not r.dynamic else None
    m.constant = constant
    for jf in ctx.repo.files:
        for nodes in jf.classes.values():
            for cls in nodes:
                try:
                    e = _read_class(ctx, jf, cls)
                except Exception:
                    e = None
                if e is not None and e.kind != "unresolved":
                    if _is_test(jf.rel) and e.cls in m.entities and not _is_test(m.entities[e.cls].file):
                        continue
                    m.add(e)
    # an attribute whose type is an @Embeddable class is embedded even without @Embedded
    for e in m.entities.values():
        for a in e.attrs.values():
            if a.kind == "basic":
                target = m.entities.get(a.type)
                if target is not None and target.kind == "embeddable" and a.java_type.split("<")[0].split(".")[-1] == a.type:
                    a.kind = "embedded"
    # Spring Boot's naming strategy applies to the entities of a module that uses Spring Boot or Spring Data
    for e in list(m.entities.values()):
        if _module(e.file) in ctx.spring_modules:
            _snake_closure(m, e)


# ------------------------------------------------------------------------------------- SQL from the model
def select_by(model: Model, e: Entity, where: str = "", alias: str = "e", tail: str = "") -> str:
    cols = ", ".join(f"{alias}.{c}" for c in model.columns(e))
    return f"SELECT {cols} FROM {model.table(e)} {alias}" + (f" WHERE {where}" if where else "") + tail


def pk_predicate(model: Model, e: Entity, alias: str = "e", param: str = ":id") -> str | None:
    pk = model.pk(e)
    if not pk:
        return None
    q = alias + "." if alias else ""
    if len(pk) == 1:
        return f"{q}{pk[0]} = {param}"
    return " AND ".join(f"{q}{c} = :{c}" for c in pk)


def _explicit(model: Model, e: Entity) -> bool:
    return model.root(e).table_explicit and all(
        a.explicit for a in model.attrs(e).values() if a.kind in ("basic", "id") or (a.kind == "to_one" and not a.mapped_by))


def _explicit_table(model: Model, e: Entity) -> bool:
    return model.root(e).table_explicit


def eager_statements(ctx: Ctx, jf, node: Node, e: Entity, skip: set[str], sink: str, line_node: Node | None = None,
                     symbol: str | None = None, in_loop: bool | None = None) -> int:
    """After a query returns entities, Hibernate loads each EAGER association it did not join with one more
    SELECT per distinct referenced row. One site per such association."""
    m = ctx.model
    n = 0
    for a in m.attrs(e).values():
        if n >= MAX_EAGER:
            break
        if a.fetch != "eager" or a.kind not in ("to_one", "to_many", "elements") or a.type in skip:
            continue
        target = m.entities.get(a.type)
        try:
            if a.kind == "to_one":
                if target is None or target.kind != "entity":
                    continue
                if a.mapped_by:
                    inv = m.inverse(e, a)
                    if inv is None:
                        continue
                    sql = select_by(m, target, f"e.{m.fk(inv[1])} = ?")
                else:
                    where = pk_predicate(m, target, "e", "?")
                    if where is None:
                        continue
                    sql = select_by(m, target, where)
                note = (f"eager {a.relation} {e.name}.{a.name}: after a query, one more SELECT per distinct referenced row "
                        "unless it is join-fetched or already in the persistence context")
            else:
                sql = collection_select(m, e, a)
                if sql is None:
                    continue
                note = f"eager collection {e.name}.{a.name}: one more SELECT per returned {e.name}"
        except Untranslatable:
            continue
        ctx.site(jf, node, sql, "jpa", m.table(target) if target is not None and target.kind == "entity" else m.table(e),
                 "eager load", "medium", note, sink=sink, line_node=line_node, symbol=symbol, in_loop=in_loop)
        n += 1
    return n


def collection_select(m: Model, owner: Entity, a: Attr) -> str | None:
    """The SELECT Hibernate runs to initialise the collection `owner.a` of one owner."""
    target = m.entities.get(a.type)
    inv = m.inverse(owner, a) if a.mapped_by else None
    if a.kind == "to_many" and target is not None and target.kind == "entity":
        if inv is not None and inv[1].kind == "to_one":
            return select_by(m, target, f"e.{m.fk(inv[1])} = ?")
        if a.relation == "OneToMany" and not a.mapped_by and not a.join_table and a.join_columns:
            return select_by(m, target, f"e.{a.join_columns[0]} = ?")
        jt, back, to = m.collection_table(owner, a)
        tpk = m.pk(target)
        if len(tpk) != 1:
            return None
        cols = ", ".join(f"e.{c}" for c in m.columns(target))
        return f"SELECT {cols} FROM {jt} j JOIN {m.table(target)} e ON e.{tpk[0]} = j.{to} WHERE j.{back} = ?"
    if a.kind == "elements":
        jt, back, value = m.collection_table(owner, a)
        emb = m.embeddable(a.type)
        cols = [m.column(x) for x in m.attrs(emb).values() if x.kind == "basic"] if emb is not None and emb.kind == "embeddable" else \
            ([a.key_column] if a.key_column else []) + [value]
        return f"SELECT {', '.join('c.' + c for c in cols)} FROM {jt} c WHERE c.{back} = ?"
    return None


# ----------------------------------------------------------------------------------- JPQL sites to SQL
def _query_annotation_context(ctx: Ctx) -> dict[tuple[str, int], tuple[object, Node, Node]]:
    """(file, line of the annotation) -> (file, annotation, method) for @Query on a method."""
    out = {}
    for jf in ctx.repo.files:
        for ann in jf.annotations:
            if _txt(ann.child_by_field_name("name")).split(".")[-1] != "Query":
                continue
            method = ann.parent.parent if ann.parent is not None else None
            if method is not None and method.type == "method_declaration":
                out[(jf.rel, ann.start_point[0] + 1)] = (jf, ann, method)
    return out


def _method_params(method: Node) -> list[tuple[str, str]]:
    out = []
    for p in _named(method.child_by_field_name("parameters")):
        nm = p.child_by_field_name("name")
        if nm is not None:
            out.append((_txt(nm), _txt(p.child_by_field_name("type"))))
    return out


def _paging_tail(params: list[tuple[str, str]], sql: str) -> tuple[str, bool]:
    """Pageable and Sort parameters add ordering and paging at run time."""
    pageable = next((n for n, t in params if _outer_type(t) in PAGING_TYPES), "")
    sort = next((n for n, t in params if _outer_type(t) == "Sort"), "")
    limit = next((n for n, t in params if _outer_type(t) == "Limit"), "")
    has_order = bool(re.search(r"\bORDER\s+BY\b(?![^()]*\))", sql, re.I))
    tail = ""
    if pageable:
        tail += (", " if has_order else " ORDER BY ") + f"«{pageable}.sort»" + f" LIMIT «{pageable}.pageSize» OFFSET «{pageable}.offset»"
    elif sort:
        tail += (", " if has_order else " ORDER BY ") + f"«{sort}»"
    if limit and not pageable:
        tail += f" LIMIT «{limit}»"
    return tail, bool(pageable)


def _returns_page(method: Node) -> bool:
    return _outer_type(_txt(method.child_by_field_name("type"))) in ("Page", "PageData", "PagedModel")


def _count_jpql(jpql: str) -> str | None:
    """The count query Spring Data derives from a JPQL query for a Page result."""
    m = re.match(r"(?is)^\s*(select\s+(distinct\s+)?(.*?)\s+)?from\s+([\w.]+)(?:\s+as)?\s+(\w+)\b(.*)$", jpql)
    if not m or re.search(r"(?i)\bgroup\s+by\b", jpql):
        return None
    alias, rest = m.group(5), m.group(6)
    if alias.upper() in ("WHERE", "JOIN", "LEFT", "INNER", "ORDER", "GROUP"):
        return None
    rest = re.sub(r"(?is)\border\s+by\b(?![^()]*\)).*$", "", rest)
    rest = re.sub(r"(?i)\bjoin\s+fetch\b", "join", rest)
    return f"select count({'distinct ' if m.group(2) else ''}{alias}) from {m.group(4)} {alias}{rest}"


def translate_jpql_sites(ctx: Ctx, sites: list[RawSite]) -> None:
    m = ctx.model
    qctx = None
    for s in sites:
        if s.engine_hint != "jpql" or s.sql is None or s.language != "java" or id(s) in ctx.not_jpql:
            continue
        STATS.seen("jpa", s.is_test)
        if not m.by_name:
            STATS.miss("jpa", "no entity mapping in the repository", s.file, s.line, s.is_test)
            continue
        if qctx is None:
            qctx = _query_annotation_context(ctx)
        hit = qctx.get((s.file, s.line)) if s.sink.endswith("Query") and s.sink.startswith("@") else None
        entity_name = ""
        params: list[tuple[str, str]] = []
        if hit is not None:
            jf, ann, method = hit
            params = _method_params(method)
            iface = jf._enclosing(method, ("interface_declaration", "class_declaration"))
            rname = _txt(iface.child_by_field_name("name")) if iface is not None else ""
            if rname in ctx.repos:
                entity_name = ctx.repos[rname][0].name
        try:
            res = orm_jpa.translate(s.sql, m, entity_name)
        except Untranslatable as exc:
            STATS.miss("jpa", str(exc), s.file, s.line, s.is_test)
            continue
        except RecursionError:
            STATS.miss("jpa", "statement nested too deeply", s.file, s.line, s.is_test)
            continue
        original = s.sql
        sql = res.sql
        notes = list(res.notes)
        is_count = "countQuery" in s.expr or bool(re.search(r"countQuery\s*=", s.expr))
        paged = False
        if hit is not None and res.kind == "select":
            jf, ann, method = hit
            args = _anno_args(ann)
            this_is_count = "countQuery" in args and _same_text(ctx, jf, args["countQuery"], original)
            if not this_is_count:
                tail, paged = _paging_tail(params, sql)
                sql += tail
        table = m.table(res.root) if res.root is not None else ""
        s.orm = {"library": "jpa", "model_or_table": table, "operation": "jpql " + res.kind,
                 "confidence": "medium" if res.assumed or notes else "high", "source": trim(original, 2000),
                 "id_from": [original, "jpql"]}
        if res.assumed:
            notes.append("a table or column name comes from the naming strategy, not from an explicit name in the mapping")
        if notes:
            s.orm["notes"] = "; ".join(notes)
        s.sql, s.resolution, s.engine_hint = sql, "orm", ""
        n = 1
        if hit is not None and res.kind == "select":
            jf, ann, method = hit
            args = _anno_args(ann)
            if paged and _returns_page(method) and "countQuery" not in args:
                cj = _count_jpql(original)
                if cj:
                    try:
                        cres = orm_jpa.translate(cj, m, entity_name)
                        ctx.site(jf, ann, cres.sql, "jpa", table, "count for Page", "medium",
                                 "the count query Spring Data derives for a Page result", sink=s.sink, symbol=s.symbol,
                                 in_loop=False, expr=s.expr)
                        n += 1
                    except (Untranslatable, RecursionError):
                        pass
            fetched = {c for c, _ in res.fetched}
            for e in res.selected[:1]:
                n += eager_statements(ctx, jf, ann, e, fetched, s.sink, symbol=s.symbol, in_loop=s.in_loop)
        STATS.hit("jpa", n, s.is_test)


def _same_text(ctx: Ctx, jf, node: Node, text: str) -> bool:
    try:
        r = jf.resolve(node, node, 0)
    except Exception:
        return False
    return r is not None and " ".join(r.text.split()) == " ".join(text.split())


# ------------------------------------------------------------------------------- Spring Data repositories
def find_repositories(ctx: Ctx) -> None:
    m = ctx.model
    pending: list[tuple[str, object, Node, str]] = []
    for jf in ctx.repo.files:
        for name, nodes in jf.classes.items():
            for node in nodes:
                if node.type != "interface_declaration":
                    continue
                ext = next((c for c in node.children if c.type == "extends_interfaces"), None)
                text = _txt(ext)
                if not text:
                    continue
                if NOT_SQL_REPOS.search(text):
                    continue
                pending.append((name, jf, node, text))
    known_bases = set(REPO_BASES)
    generic_bases: set[str] = set()
    for _ in range(4):
        grew = False
        for name, jf, node, text in pending:
            if name in ctx.repos or name in generic_bases:
                continue
            mt = re.search(r"\b(" + "|".join(sorted(known_bases | generic_bases, key=len, reverse=True)) + r")\s*<\s*([\w.]+)\s*[,>]", text)
            if mt is None:
                if any(re.search(r"\b" + re.escape(b) + r"\b", text) for b in known_bases) and name not in known_bases:
                    # `interface Base<T, ID> extends JpaRepository<T, ID>`: a base other repositories extend
                    pass
                continue
            arg = mt.group(2).split(".")[-1]
            e = m.entities.get(arg)
            if e is not None and e.kind == "entity":
                ctx.repos[name] = (e, jf, node)
                grew = True
            else:
                tparams = _txt(node.child_by_field_name("type_parameters"))
                if re.search(r"\b" + re.escape(arg) + r"\b", tparams):
                    generic_bases.add(name)
                    grew = True
                else:
                    ctx.repo_misses[name] = "entity class of the repository is not a mapped entity in the repository"
        if not grew:
            break
    # an entity of a plain module that a Spring Data repository manages is named by Spring's strategy too
    for e, jf, _node in ctx.repos.values():
        if _module(jf.rel) in getattr(ctx, "spring_modules", ()):
            _snake_closure(m, e)


SUBJECT = re.compile(r"^(find|read|get|query|search|stream|count|exists|delete|remove)([A-Z]\w*?)??By([A-Z]\w*)?$")
PART_KEYWORDS = [
    ("IsNotNull", "notnull", 0), ("NotNull", "notnull", 0), ("IsNull", "null", 0), ("Null", "null", 0),
    ("IsBetween", "between", 2), ("Between", "between", 2),
    ("IsLessThanEqual", "<=", 1), ("LessThanEqual", "<=", 1), ("IsLessThan", "<", 1), ("LessThan", "<", 1),
    ("IsGreaterThanEqual", ">=", 1), ("GreaterThanEqual", ">=", 1), ("IsGreaterThan", ">", 1), ("GreaterThan", ">", 1),
    ("IsAfter", ">", 1), ("After", ">", 1), ("IsBefore", "<", 1), ("Before", "<", 1),
    ("IsNotLike", "notlike", 1), ("NotLike", "notlike", 1), ("IsLike", "like", 1), ("Like", "like", 1),
    ("IsStartingWith", "starts", 1), ("StartingWith", "starts", 1), ("StartsWith", "starts", 1),
    ("IsEndingWith", "ends", 1), ("EndingWith", "ends", 1), ("EndsWith", "ends", 1),
    ("IsNotContaining", "notcontains", 1), ("NotContaining", "notcontains", 1), ("NotContains", "notcontains", 1),
    ("IsContaining", "contains", 1), ("Containing", "contains", 1), ("Contains", "contains", 1),
    ("IsNotIn", "notin", 1), ("NotIn", "notin", 1), ("IsIn", "in", 1), ("In", "in", 1),
    ("IsTrue", "true", 0), ("True", "true", 0), ("IsFalse", "false", 0), ("False", "false", 0),
    ("IsNotEmpty", "notempty", 0), ("NotEmpty", "notempty", 0), ("IsEmpty", "empty", 0), ("Empty", "empty", 0),
    ("MatchesRegex", "regex", 1), ("Matches", "regex", 1), ("Regex", "regex", 1),
    ("IsNot", "<>", 1), ("Not", "<>", 1), ("Equals", "=", 1), ("Is", "=", 1),
]
CRUD_METHODS = {"findById", "findAll", "findAllById", "existsById", "count", "save", "saveAll", "saveAndFlush",
                "saveAllAndFlush", "deleteById", "delete", "deleteAll", "deleteAllById", "deleteAllInBatch",
                "deleteAllByIdInBatch", "deleteInBatch", "getReferenceById", "getById", "getOne", "findOne", "exists",
                "flush"}


def _property_path(m: Model, e: Entity, prop: str) -> str | None:
    """`AddressZipCode` -> address.zipCode, the way Spring Data walks a property expression."""
    def walk(owner: Entity, rest: str) -> list[str] | None:
        if "_" in rest:
            head, tail = rest.split("_", 1)
            a = m.attr(owner, _decap(head))
            if a is None or not tail:
                return None
            nxt = m.entities.get(a.type)
            sub = walk(nxt, tail) if nxt is not None and a.kind in ("to_one", "embedded", "embedded_id", "to_many") else None
            return [a.name] + sub if sub else None
        a = owner.attrs.get(_decap(rest)) or m.attrs(owner).get(_decap(rest))
        if a is not None:
            return [a.name]
        cuts = [i for i in range(len(rest) - 1, 0, -1) if rest[i].isupper()]
        for i in cuts:
            a = m.attrs(owner).get(_decap(rest[:i]))
            if a is None or a.kind not in ("to_one", "embedded", "embedded_id", "to_many"):
                continue
            nxt = m.entities.get(a.type)
            sub = walk(nxt, rest[i:]) if nxt is not None else None
            if sub:
                return [a.name] + sub
        return None
    path = walk(e, prop)
    return ".".join(path) if path else None


def derived_jpql(m: Model, e: Entity, name: str, params: list[tuple[str, str]]) -> tuple[str, str, int | None, list[str]] | None:
    """(operation, JPQL, limit, notes) for a Spring Data derived query method name, or None when it is not one.
    Raises Untranslatable when it is one and a property cannot be resolved."""
    mt = SUBJECT.match(name)
    if mt is None:
        return None
    verb, subject, rest = mt.group(1), mt.group(2) or "", mt.group(3) or ""
    op = {"count": "count", "exists": "exists", "delete": "delete", "remove": "delete"}.get(verb, "find")
    distinct = "Distinct" in subject
    limit = None
    lm = re.search(r"(First|Top)(\d*)", subject)
    if lm:
        limit = int(lm.group(2) or 1)
    pred, _, order = rest.partition("OrderBy") if not rest.startswith("OrderBy") else ("", "", rest[len("OrderBy"):])
    values = [n for n, t in params if _outer_type(t) not in PAGING_TYPES + ("Sort", "Limit", "Class", "ScrollPosition")]
    vi = 0
    notes: list[str] = []

    def take() -> str:
        nonlocal vi
        vi += 1
        return ":" + values[vi - 1] if vi <= len(values) else "?"

    ors = []
    all_ignore = False
    if pred.endswith("AllIgnoreCase") or pred.endswith("AllIgnoringCase"):
        all_ignore = True
        pred = re.sub(r"AllIgnor(e|ing)Case$", "", pred)
    for or_part in (re.split(r"Or(?=[A-Z])", pred) if pred else []):
        ands = []
        for part in re.split(r"And(?=[A-Z])", or_part):
            if not part:
                continue
            ignore = all_ignore
            g = re.search(r"(IgnoreCase|IgnoringCase)$", part)
            if g:
                ignore = True
                part = part[: g.start()]
            kw, nargs, prop = "=", 1, part
            for suffix, k, n in PART_KEYWORDS:
                if part.endswith(suffix) and len(part) > len(suffix) and _property_path(m, e, part[: -len(suffix)]) is not None:
                    kw, nargs, prop = k, n, part[: -len(suffix)]
                    break
            path = _property_path(m, e, prop)
            if path is None:
                raise Untranslatable("derived query: property not found on the entity")
            lhs = f"e.{path}"
            wrap = (lambda x: f"upper({x})") if ignore else (lambda x: x)
            if kw in ("=", "<>", "<", "<=", ">", ">="):
                ands.append(f"{wrap(lhs)} {kw} {wrap(take())}")
            elif kw == "null":
                ands.append(f"{lhs} is null")
            elif kw == "notnull":
                ands.append(f"{lhs} is not null")
            elif kw == "between":
                ands.append(f"{lhs} between {take()} and {take()}")
            elif kw in ("like", "notlike"):
                ands.append(f"{wrap(lhs)} {'not ' if kw == 'notlike' else ''}like {wrap(take())}")
            elif kw == "starts":
                ands.append(f"{wrap(lhs)} like {wrap('concat(' + take() + ', ' + chr(39) + '%' + chr(39) + ')')}")
            elif kw == "ends":
                ands.append(f"{wrap(lhs)} like {wrap('concat(' + chr(39) + '%' + chr(39) + ', ' + take() + ')')}")
            elif kw in ("contains", "notcontains"):
                ands.append(f"{wrap(lhs)} {'not ' if kw == 'notcontains' else ''}like "
                            f"{wrap('concat(' + chr(39) + '%' + chr(39) + ', ' + take() + ', ' + chr(39) + '%' + chr(39) + ')')}")
            elif kw in ("in", "notin"):
                ands.append(f"{lhs} {'not ' if kw == 'notin' else ''}in ({take()})")
            elif kw in ("true", "false"):
                ands.append(f"{lhs} = {kw}")
            elif kw in ("empty", "notempty"):
                ands.append(f"{lhs} is {'not ' if kw == 'notempty' else ''}empty")
            else:
                raise Untranslatable("derived query: regular-expression keyword")
        if ands:
            ors.append(" and ".join(ands))
    where = ""
    if ors:
        where = " where " + (" or ".join(ors) if len(ors) > 1 else ors[0])
    order_sql = ""
    if order:
        items = []
        for om in re.finditer(r"(.+?)(Asc|Desc)(?=[A-Z]|$)|(.+)$", order):
            prop, direction = (om.group(1), om.group(2)) if om.group(1) else (om.group(3), "Asc")
            path = _property_path(m, e, prop)
            if path is None:
                raise Untranslatable("derived query: ORDER BY property not found on the entity")
            items.append(f"e.{path} {direction.lower()}")
        order_sql = " order by " + ", ".join(items)
    if op == "count":
        jpql = f"select count({'distinct ' if distinct else ''}e) from {e.name} e{where}"
    elif op == "exists":
        jpql = f"select 1 from {e.name} e{where}"
        limit = 1
    else:
        jpql = f"select {'distinct ' if distinct else ''}e from {e.name} e{where}{order_sql}"
    return op, jpql, limit, notes


def repository_methods(ctx: Ctx) -> None:
    m = ctx.model
    for rname, (e, jf, node) in ctx.repos.items():
        body = node.child_by_field_name("body")
        test = _is_test(jf.rel)
        for meth in _named(body):
            if meth.type != "method_declaration" or meth.child_by_field_name("body") is not None:
                continue
            an = _annos(meth)
            if "Query" in an or "Procedure" in an:
                continue                       # reported as a JPQL or native query site
            name_node = meth.child_by_field_name("name")
            name = _txt(name_node)
            params = _method_params(meth)
            STATS.seen("spring-data", test)
            sink = f"{rname}.{name}"
            if name in CRUD_METHODS:
                n = crud_sites(ctx, jf, meth, e, name, [t for _, t in params], [n for n, _ in params], sink, line_node=name_node)
                if n:
                    STATS.hit("spring-data", n, test)
                else:
                    STATS.miss("spring-data", "repository method without a fixed statement", jf.rel, meth.start_point[0] + 1, test)
                continue
            if any(_outer_type(t) in ("Specification", "Example", "Predicate") for _, t in params):
                STATS.miss("spring-data", "Specification / Example / Querydsl predicate: built at run time", jf.rel, meth.start_point[0] + 1, test)
                continue
            try:
                d = derived_jpql(m, e, name, params)
                if d is None:
                    STATS.miss("spring-data", "method name is not a derived query (custom implementation or named query)",
                               jf.rel, meth.start_point[0] + 1, test)
                    continue
                op, jpql, limit, notes = d
                res = orm_jpa.translate(jpql, m)
            except Untranslatable as exc:
                STATS.miss("spring-data", str(exc), jf.rel, meth.start_point[0] + 1, test)
                continue
            sql = res.sql
            notes = notes + list(res.notes)
            graph = entity_graph(ctx, jf, an, e)
            if graph:
                sql, gnote = graph_joins(m, e, sql, graph)
                notes.append(gnote)
            paged = False
            if op == "find":
                if limit is not None:
                    sql += f" LIMIT {limit}"
                tail, paged = _paging_tail(params, sql)
                if not (limit is not None and "LIMIT" in tail):
                    sql += tail
            elif op == "exists":
                sql += " LIMIT 1"
            conf = "medium" if res.assumed or res.notes else "high"
            if res.assumed:
                notes.append("a table or column name comes from the naming strategy, not from an explicit name in the mapping")
            table = m.table(e)
            ctx.site(jf, meth, sql, "spring-data", table, "derived " + op, conf, notes, sink=sink, line_node=name_node,
                     in_loop=False, expr=name)
            n = 1
            if op == "delete":
                where = pk_predicate(m, e, "", "?")
                if where:
                    ctx.site(jf, meth, f"DELETE FROM {table} WHERE {where}", "spring-data", table, "derived delete", "medium",
                             "a derived delete loads the matching entities, then deletes each one by its id: one DELETE per row",
                             sink=sink, line_node=name_node, in_loop=False, expr=name)
                    n += 1
            if op == "find":
                if paged and _returns_page(meth):
                    try:
                        cres = orm_jpa.translate(_count_jpql(jpql) or "", m)
                        ctx.site(jf, meth, cres.sql, "spring-data", table, "count for Page", conf,
                                 "the count query Spring Data runs for a Page result", sink=sink, line_node=name_node,
                                 in_loop=False, expr=name)
                        n += 1
                    except Untranslatable:
                        pass
                n += eager_statements(ctx, jf, meth, e, {m.attr(e, g.split(".")[0]).type for g in graph if m.attr(e, g.split(".")[0])},
                                      sink, line_node=name_node, in_loop=False)
            STATS.hit("spring-data", n, test)


def entity_graph(ctx: Ctx, jf, an: dict, e: Entity) -> list[str]:
    if "EntityGraph" not in an:
        return []
    args = an["EntityGraph"][0]
    return [p for p in (ctx.sval(jf, x) for x in _items(args.get("attributePaths"))) if p]


def graph_joins(m: Model, e: Entity, sql: str, paths: list[str]) -> tuple[str, str]:
    """@EntityGraph(attributePaths): the named associations are fetched in the same SELECT with LEFT JOINs."""
    joins, cols, done = [], [], []
    for k, p in enumerate(paths):
        a = m.attr(e, p.split(".")[0])
        target = m.entities.get(a.type) if a is not None else None
        if a is None or target is None or target.kind != "entity" or "." in p:
            continue
        q = f"g{k}"
        tpk, opk = m.pk(target), m.pk(e)
        if a.kind == "to_one" and not a.mapped_by and len(tpk) == 1:
            joins.append(f"LEFT JOIN {m.table(target)} {q} ON {q}.{tpk[0]} = e.{m.fk(a)}")
        elif a.kind == "to_many" and a.mapped_by and len(opk) == 1 and m.inverse(e, a) is not None and m.inverse(e, a)[1].kind == "to_one":
            joins.append(f"LEFT JOIN {m.table(target)} {q} ON {q}.{m.fk(m.inverse(e, a)[1])} = e.{opk[0]}")
        else:
            continue
        cols.extend(f"{q}.{c}" for c in m.columns(target))
        done.append(p)
    if not joins:
        return sql, "@EntityGraph: the named paths could not be resolved to joins"
    mt = re.match(r"(?s)^(SELECT .*?)( FROM \S+ e)(.*)$", sql)
    if mt is None:
        return sql, "@EntityGraph: not applied"
    return (mt.group(1) + ", " + ", ".join(cols) + mt.group(2) + " " + " ".join(joins) + mt.group(3),
            "@EntityGraph: " + ", ".join(done) + " fetched with LEFT JOIN in the same statement")


def crud_sites(ctx: Ctx, jf, node: Node, e: Entity, name: str, arg_types: list[str], arg_names: list[str], sink: str,
               line_node: Node | None = None, in_loop: bool | None = None, library: str = "spring-data") -> int:
    """Sites for one of the methods every Spring Data repository inherits. Returns how many were added."""
    m = ctx.model
    table = m.table(e)
    conf = "high" if _explicit(m, e) else "medium"
    base_note = "" if conf == "high" else "a table or column name comes from the naming strategy, not from an explicit name in the mapping"
    pkp = pk_predicate(m, e, "e", ":id")
    pkp_bare = pk_predicate(m, e, "", ":id")
    cols = m.columns(e)
    outer = [_outer_type(t) for t in arg_types]

    def add(sql: str, op: str, note: str = "", confidence: str = conf) -> None:
        ctx.site(jf, node, sql, library, table, op, confidence, "; ".join(x for x in (note, base_note) if x), sink=sink,
                 line_node=line_node, in_loop=in_loop)

    n = 0
    if name in ("findById", "findOne", "getById", "getOne", "getReferenceById") and pkp:
        if any(t in ("Specification", "Example", "Predicate") for t in outer):
            return 0
        note = "returns a lazy reference; the SELECT runs on first access" if name in ("getById", "getOne", "getReferenceById") else ""
        add(_find_sql(m, e, pkp), "find by id", note)
        n = 1
    elif name == "findAll":
        if any(t in ("Specification", "Example", "Predicate") for t in outer):
            return 0
        sql = select_by(m, e)
        tail, paged = _paging_tail(list(zip(arg_names, arg_types)), sql)
        add(sql + tail, "find all")
        n = 1
        if paged:
            add(f"SELECT COUNT({'e.' + m.pk(e)[0] if len(m.pk(e)) == 1 else '*'}) FROM {table} e", "count for Page",
                "the count query Spring Data runs for a Page result")
            n += 1
        n += eager_statements(ctx, jf, node, e, set(), sink, line_node=line_node, in_loop=in_loop)
    elif name == "findAllById" and len(m.pk(e)) == 1:
        add(select_by(m, e, f"e.{m.pk(e)[0]} IN (:ids)"), "find by ids")
        n = 1 + eager_statements(ctx, jf, node, e, set(), sink, line_node=line_node, in_loop=in_loop)
    elif name in ("existsById",) and pkp:
        add(f"SELECT COUNT(*) FROM {table} e WHERE {pkp}", "exists by id")
        n = 1
    elif name == "count" and not arg_types:
        add(f"SELECT COUNT(*) FROM {table} e", "count")
        n = 1
    elif name in ("save", "saveAndFlush", "saveAll", "saveAllAndFlush") and cols:
        many = " (one statement per entity)" if "All" in name else ""
        add(f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})", "save",
            "save: INSERT for a new entity; for an existing one a SELECT by id (when detached) and an UPDATE at flush" + many,
            "medium")
        n = 1
    elif name in ("deleteById", "delete") and pkp_bare:
        add(f"DELETE FROM {table} WHERE {pk_predicate(m, e, '', '?')}", "delete",
            "deleteById loads the entity first (SELECT by id), then deletes it" if name == "deleteById" else "runs at flush", "medium")
        n = 1
    elif name in ("deleteAll", "deleteAllById") and pkp_bare:
        add(f"DELETE FROM {table} WHERE {pk_predicate(m, e, '', '?')}", "delete",
            "loads the entities, then one DELETE per entity", "medium")
        n = 1
    elif name in ("deleteAllInBatch", "deleteInBatch", "deleteAllByIdInBatch"):
        if not arg_types:
            add(f"DELETE FROM {table}", "delete all in batch")
        elif len(m.pk(e)) == 1:
            add(f"DELETE FROM {table} WHERE {m.pk(e)[0]} IN (:ids)", "delete in batch")
        else:
            return 0
        n = 1
    return n


def _find_sql(m: Model, e: Entity, where: str) -> str:
    """`find` by id: Hibernate joins the EAGER to-one associations in the same SELECT."""
    cols = [f"e.{c}" for c in m.columns(e)]
    joins = []
    k = 0
    for a in m.attrs(e).values():
        if a.kind == "to_one" and a.fetch == "eager" and not a.mapped_by:
            target = m.entities.get(a.type)
            tpk = m.pk(target) if target is not None and target.kind == "entity" else []
            if len(tpk) != 1 or k >= MAX_EAGER:
                continue
            q = f"j{k}"
            k += 1
            joins.append(f" LEFT JOIN {m.table(target)} {q} ON {q}.{tpk[0]} = e.{m.fk(a)}")
            cols.extend(f"{q}.{c}" for c in m.columns(target))
    return f"SELECT {', '.join(cols)} FROM {m.table(e)} e" + "".join(joins) + f" WHERE {where}"


# ------------------------------------------------------------------- calls: repositories, EntityManager
def _decl_type(ctx: Ctx, jf, name: str, at: Node) -> str:
    """The declared type of a local variable, parameter, loop variable or field, as written."""
    n = at.parent
    while n is not None:
        if n.type == "enhanced_for_statement":
            nm = n.child_by_field_name("name")
            if nm is not None and _txt(nm) == name:
                return _txt(n.child_by_field_name("type"))
        elif n.type == "lambda_expression":
            params = n.child_by_field_name("parameters")
            if params is not None and params.type == "formal_parameters":
                for p in _named(params):
                    if _txt(p.child_by_field_name("name")) == name:
                        return _txt(p.child_by_field_name("type"))
        n = n.parent
    for func in jf._scopes(at):
        t = jf.scope(func).types.get(name, "")
        if t:
            return t
    t = jf.field_types.get(name, "")
    if t:
        return t
    cls = jf._enclosing(at, ("class_declaration",))
    seen: set[str] = set()
    queue = list(jf.supers(cls)) if cls is not None else []
    while queue:
        sup = queue.pop(0)
        if sup in seen:
            continue
        seen.add(sup)
        for sjf, snode in ctx.repo.classes.get(sup, ()):
            t = sjf.field_types.get(name, "")
            if t:
                return t
            queue.extend(sjf.supers(snode))
    return ""


def _receiver_type(ctx: Ctx, jf, obj: Node | None, at: Node) -> str:
    if obj is None:
        return ""
    if obj.type == "identifier":
        return _decl_type(ctx, jf, _txt(obj), at)
    if obj.type == "field_access" and _txt(obj.child_by_field_name("object")) == "this":
        return jf.field_types.get(_txt(obj.child_by_field_name("field")), "")
    return ""


def _expr_entity(ctx: Ctx, jf, arg: Node, at: Node) -> Entity | None:
    """The entity class of an argument: a typed variable, `new X(...)`, or a cast."""
    m = ctx.model
    t = ""
    if arg.type == "identifier":
        t = _decl_type(ctx, jf, _txt(arg), at)
        if t == "var" or not t:
            for func in jf._scopes(at):
                for kind, _node, payload in jf.scope(func).events.get(_txt(arg), ()):
                    if kind == "set" and payload.type == "object_creation_expression":
                        t = _txt(payload.child_by_field_name("type"))
    elif arg.type == "object_creation_expression":
        t = _txt(arg.child_by_field_name("type"))
    elif arg.type == "cast_expression":
        t = _txt(arg.child_by_field_name("type"))
    e = m.entities.get(_outer_type(t)) if t else None
    return e if e is not None and e.kind == "entity" else None


EM_METHODS = {"find", "persist", "merge", "remove", "getReference", "refresh"}
EM_TYPES = {"EntityManager", "Session", "StatelessSession", "TestEntityManager"}
EM_NAMES = re.compile(r"^(em|entityManager|session|manager|entityMgr)$", re.I)
REPO_NAMES = re.compile(r"(repo|repository|dao)$", re.I)
CRITERIA_CALLS = {"getCriteriaBuilder"}


def call_sites(ctx: Ctx) -> None:
    m = ctx.model
    for jf in ctx.repo.files:
        test = _is_test(jf.rel)
        for call in jf.calls:
            name = _txt(call.child_by_field_name("name"))
            if name in CRITERIA_CALLS:
                STATS.seen("jpa-criteria", test)
                STATS.miss("jpa-criteria", "Criteria API: the query is assembled from objects at run time", jf.rel, call.start_point[0] + 1, test)
                continue
            if name not in CRUD_METHODS and name not in EM_METHODS:
                continue
            obj = call.child_by_field_name("object")
            if obj is None:
                continue
            args = _named(call.child_by_field_name("arguments"))
            rtype = _outer_type(_receiver_type(ctx, jf, obj, call))
            obj_text = _txt(obj)
            if name in EM_METHODS and (rtype in EM_TYPES or (not rtype and EM_NAMES.match(obj_text.split(".")[-1]))):
                if not m.by_name:
                    continue
                STATS.seen("jpa-entitymanager", test)
                n, why = _em_site(ctx, jf, call, name, args, obj_text)
                if n:
                    STATS.hit("jpa-entitymanager", n, test)
                else:
                    STATS.miss("jpa-entitymanager", why, jf.rel, call.start_point[0] + 1, test)
                continue
            if name not in CRUD_METHODS or name == "flush":
                continue
            if rtype in ctx.repos:
                e = ctx.repos[rtype][0]
                STATS.seen("spring-data", test)
                if any(a.type == "identifier" and _outer_type(_decl_type(ctx, jf, _txt(a), call)) in ("Specification", "Example", "Predicate")
                       for a in args) and name in ("findAll", "findOne", "count", "exists", "delete"):
                    STATS.miss("spring-data", "Specification / Example / Querydsl predicate: built at run time", jf.rel, call.start_point[0] + 1, test)
                    continue
                types, names = [], []
                for a in args:
                    t = _decl_type(ctx, jf, _txt(a), call) if a.type == "identifier" else ""
                    if not t and a.type == "method_invocation" and _txt(a.child_by_field_name("object")) in ("PageRequest", "Pageable"):
                        t = "Pageable"
                    if not t and a.type == "method_invocation" and _txt(a.child_by_field_name("object")) == "Sort":
                        t = "Sort"
                    types.append(t)
                    names.append(trim(_txt(a), 40))
                if name == "count" and args:
                    STATS.miss("spring-data", "Specification / Example / Querydsl predicate: built at run time", jf.rel, call.start_point[0] + 1, test)
                    continue
                n = crud_sites(ctx, jf, call, e, name, types, names, f"{obj_text}.{name}", line_node=call.child_by_field_name("name"))
                if n:
                    STATS.hit("spring-data", n, test)
                else:
                    STATS.miss("spring-data", "repository method without a fixed statement", jf.rel, call.start_point[0] + 1, test)
            elif (rtype in ctx.repo_misses or (rtype in ("JpaRepository", "CrudRepository", "PagingAndSortingRepository"))
                  or (not rtype and obj.type == "method_invocation" and REPO_NAMES.search(_txt(obj.child_by_field_name("name"))))):
                STATS.seen("spring-data", test)
                STATS.miss("spring-data", ctx.repo_misses.get(rtype, "repository of a generic or unknown entity type: the table is decided by a subclass"),
                           jf.rel, call.start_point[0] + 1, test)


def _em_site(ctx: Ctx, jf, call: Node, name: str, args: list[Node], obj_text: str) -> tuple[int, str]:
    m = ctx.model
    sink = f"{obj_text}.{name}"
    if name in ("find", "getReference"):
        if not args:
            return 0, "no entity class argument"
        t = _txt(args[0])
        if not t.endswith(".class"):
            return 0, "entity class passed as a variable"
        e = m.entities.get(t[:-6].split(".")[-1])
        if e is None or e.kind != "entity":
            return 0, "entity not found: mapping not in the repository"
        where = pk_predicate(m, e, "e", ":id")
        if where is None:
            return 0, "entity without a mapped @Id"
        conf = "high" if _explicit(m, e) else "medium"
        note = "returns a lazy reference; the SELECT runs on first access" if name == "getReference" else \
            "served from the persistence context when the entity is already loaded"
        lock = " ".join(_txt(a) for a in args[2:])
        tail = " FOR UPDATE" if re.search(r"PESSIMISTIC_(WRITE|FORCE_INCREMENT)", lock) else " FOR SHARE" if "PESSIMISTIC_READ" in lock else ""
        ctx.site(jf, call, _find_sql(m, e, where) + tail, "jpa", m.table(e), "find by id", conf, note, sink=sink,
                 line_node=call.child_by_field_name("name"))
        return 1, ""
    if not args:
        return 0, "no entity argument"
    e = _expr_entity(ctx, jf, args[0], call)
    if e is None:
        return 0, "entity type of the argument is not known statically"
    table, cols = m.table(e), m.columns(e)
    if not cols:
        return 0, "entity without mapped columns"
    conf = "medium"
    line_node = call.child_by_field_name("name")
    if name == "persist":
        ctx.site(jf, call, f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})", "jpa", table,
                 "persist", conf, "runs at flush; cascaded associations add their own statements", sink=sink, line_node=line_node)
    elif name == "merge":
        pk = set(m.pk(e))
        where = pk_predicate(m, e, "", "?")
        if where is None:
            return 0, "entity without a mapped @Id"
        ctx.site(jf, call, f"UPDATE {table} SET {', '.join(c + ' = ?' for c in cols if c not in pk)} WHERE {where}", "jpa", table,
                 "merge", conf, "merge: SELECT by id when the entity is detached, then INSERT or UPDATE at flush", sink=sink, line_node=line_node)
    elif name == "remove":
        where = pk_predicate(m, e, "", "?")
        if where is None:
            return 0, "entity without a mapped @Id"
        ctx.site(jf, call, f"DELETE FROM {table} WHERE {where}", "jpa", table, "remove", conf,
                 "runs at flush; cascaded associations add their own statements", sink=sink, line_node=line_node)
    elif name == "refresh":
        where = pk_predicate(m, e, "e", "?")
        if where is None:
            return 0, "entity without a mapped @Id"
        ctx.site(jf, call, select_by(m, e, where), "jpa", table, "refresh", conf, "", sink=sink, line_node=line_node)
    return 1, ""


# ----------------------------------------------------------------------------- lazy associations in loops
def lazy_in_loops(ctx: Ctx) -> None:
    """Reads of a LAZY association: `owner.getChildren()` on a variable whose declared type is a mapped entity.
    Each owner's association is loaded by its own SELECT on first access, so the read inside a loop over owners is
    the JPA N+1 (`in_loop`); outside a loop it is still one query, and a loop in a caller makes it N.
    Proven: the receiver's declared type is an entity and the getter belongs to a lazy association of it.
    Assumed: the entity is managed and the query that loaded it did not fetch the association."""
    m = ctx.model
    getters: dict[str, list[tuple[Entity, Attr]]] = {}
    entity_classes: set[str] = set()
    for e in m.entities.values():
        entity_classes.add(e.cls)
        if e.kind != "entity":
            continue
        for a in m.attrs(e).values():
            if a.fetch == "lazy" and a.kind in ("to_many", "elements", "to_one"):
                getters.setdefault("get" + a.name[:1].upper() + a.name[1:], []).append((e, a))
    if not getters:
        return
    for jf in ctx.repo.files:
        test = _is_test(jf.rel)
        per_method: dict[int, int] = {}
        seen: set[tuple[int, str, str, str]] = set()
        for call in jf.calls:
            name = _txt(call.child_by_field_name("name"))
            if name not in getters or _named(call.child_by_field_name("arguments")):
                continue
            obj = call.child_by_field_name("object")
            if obj is None:
                continue
            if obj.type == "field_access" and _txt(obj.child_by_field_name("object")) == "this":
                var = _txt(obj.child_by_field_name("field"))
            elif obj.type == "identifier":
                var = _txt(obj)
            else:
                continue
            cls = jf._enclosing(call, ("class_declaration",))
            if cls is not None and _txt(cls.child_by_field_name("name")) in entity_classes:
                continue                # the mapping class itself
            vtype = _decl_type(ctx, jf, var, call)
            typed = bool(vtype) and vtype != "var"
            if not typed:
                loop = _loop_binding(jf, call, var)
                vtype = _infer_loop_type(ctx, jf, loop[0], var) if loop is not None else ""
                if not vtype:
                    if loop is not None:
                        STATS.seen("jpa-lazy", test)
                        STATS.miss("jpa-lazy", "type of the loop variable is not known statically", jf.rel, call.start_point[0] + 1, test)
                    continue
            e = m.entities.get(_outer_type(vtype))
            if e is None or e.kind != "entity":
                continue                # not an entity: not database access
            a = m.attr(e, _decap(name[3:]))
            if a is None or a.fetch != "lazy" or a.kind not in ("to_many", "elements", "to_one"):
                continue
            STATS.seen("jpa-lazy", test)
            line = call.start_point[0] + 1
            top = jf._enclosing(call, ("method_declaration", "constructor_declaration"))
            key = (top.id if top is not None else 0, var, e.cls, a.name)
            if key in seen:
                STATS.miss("jpa-lazy", "same association of the same variable read again (loaded once)", jf.rel, line, test)
                continue
            target = m.entities.get(a.type)
            in_loop = jf.in_loop(call)
            what = a.relation or "collection"
            notes = [f"lazy {what} {e.name}.{a.name}: loaded by its own SELECT on first access, once per {e.name}"
                     + ("; here inside a loop (N+1)" if in_loop else "; a loop in a caller makes it one query per item"),
                     "assumed: the entity is managed and the loading query did not fetch this association"]
            conf = "medium" if typed else "low"
            try:
                if a.kind == "to_one":
                    parent = call.parent
                    used = parent is not None and parent.type == "method_invocation" and parent.child_by_field_name("object") is not None \
                        and parent.child_by_field_name("object").id == call.id
                    tid = m.pk_attr(target) if target is not None else None
                    if not used or target is None or target.kind != "entity":
                        STATS.miss("jpa-lazy", "lazy to-one read without touching its state (no query)", jf.rel, line, test)
                        continue
                    next_name = _txt(parent.child_by_field_name("name"))
                    if tid is not None and next_name == "get" + tid.name[:1].upper() + tid.name[1:]:
                        STATS.miss("jpa-lazy", "lazy to-one read without touching its state (no query)", jf.rel, line, test)
                        continue
                    where = pk_predicate(m, target, "e", "?")
                    if where is None:
                        STATS.miss("jpa-lazy", "entity without a mapped @Id", jf.rel, line, test)
                        continue
                    sql = select_by(m, target, where)
                    notes.append("an entity already in the persistence context is not loaded again")
                else:
                    sql = collection_select(m, e, a)
                    if sql is None:
                        STATS.miss("jpa-lazy", "collection mapping not resolved", jf.rel, line, test)
                        continue
            except Untranslatable as exc:
                STATS.miss("jpa-lazy", str(exc), jf.rel, line, test)
                continue
            if a.batch_size:
                notes.append(f"@BatchSize({a.batch_size}): Hibernate loads up to {a.batch_size} owners' collections per SELECT, so about N/{a.batch_size} queries")
                conf = "low"
            if top is not None:
                per_method[top.id] = per_method.get(top.id, 0) + 1
                if per_method[top.id] > MAX_LAZY:
                    STATS.miss("jpa-lazy", "over the per-method limit (orm_max_lazy_per_method)", jf.rel, line, test)
                    continue
            seen.add(key)
            ctx.site(jf, call, sql, "jpa", m.table(target) if target is not None and target.kind == "entity" else m.table(e),
                     "lazy load", conf, notes, sink=f"{var}.{name}", line_node=call.child_by_field_name("name"), in_loop=in_loop)
            STATS.hit("jpa-lazy", 1, test)


LOOP_LAMBDAS = {"forEach", "forEachOrdered", "map", "flatMap", "filter", "peek", "anyMatch", "allMatch", "noneMatch",
                "mapToInt", "mapToLong", "mapToObj", "collect", "sorted", "removeIf", "takeWhile", "dropWhile"}


def _loop_binding(jf, call: Node, var: str) -> tuple[Node, str, bool] | None:
    """The loop that binds `var`, when `call` is inside its body: (loop node, declared type or "", typed)."""
    n = call.parent
    while n is not None and n.type not in ("method_declaration", "constructor_declaration", "class_declaration"):
        if n.type == "enhanced_for_statement":
            nm = n.child_by_field_name("name")
            if nm is not None and _txt(nm) == var:
                t = _txt(n.child_by_field_name("type"))
                return n, ("" if t == "var" else t), t != "var"
        elif n.type == "lambda_expression":
            params = n.child_by_field_name("parameters")
            names: list[tuple[str, str]] = []
            if params is not None and params.type == "identifier":
                names = [(_txt(params), "")]
            elif params is not None and params.type == "inferred_parameters":
                names = [(_txt(c), "") for c in params.named_children]
            elif params is not None:
                names = [(_txt(p.child_by_field_name("name")), _txt(p.child_by_field_name("type"))) for p in _named(params)]
            hit = next((t for nme, t in names if nme == var), None)
            if hit is not None:
                p = n.parent
                if p is not None and p.type == "argument_list" and p.parent is not None and p.parent.type == "method_invocation" \
                        and _txt(p.parent.child_by_field_name("name")) in LOOP_LAMBDAS:
                    return n, hit, bool(hit)
                return None
        n = n.parent
    return None


def _infer_loop_type(ctx: Ctx, jf, loop: Node, var: str) -> str:
    """Element type of what the loop iterates: `for (var x : list)` or `list.forEach(x -> ...)` with a declared
    `List<Entity> list`, also through `.stream()`."""
    src: Node | None = None
    if loop.type == "enhanced_for_statement":
        src = loop.child_by_field_name("value")
    else:
        inv = loop.parent.parent if loop.parent is not None else None
        src = inv.child_by_field_name("object") if inv is not None else None
    hops = 0
    while src is not None and src.type == "method_invocation" and hops < 6:
        nm = _txt(src.child_by_field_name("name"))
        if nm in ("stream", "parallelStream", "filter", "sorted", "distinct", "limit", "skip", "peek", "iterator", "values"):
            src = src.child_by_field_name("object")
            hops += 1
            continue
        if nm.startswith("get") and not _named(src.child_by_field_name("arguments")):
            # owner.getChildren(): the element type of a mapped collection
            obj = src.child_by_field_name("object")
            if obj is not None and obj.type == "identifier":
                owner = ctx.model.entities.get(_outer_type(_decl_type(ctx, jf, _txt(obj), loop)))
                a = ctx.model.attr(owner, _decap(nm[3:])) if owner is not None else None
                if a is not None and a.kind == "to_many":
                    return a.type
        return ""
    if src is not None and src.type == "identifier":
        t = _decl_type(ctx, jf, _txt(src), loop)
        if "<" in t:
            return _simple_type(t)
    return ""


# ------------------------------------------------------------------------------------------------ driver
def apply_settings(settings: dict | None) -> None:
    global MAX_EAGER, MAX_LAZY
    from . import orm_stats
    settings = settings or {}
    MAX_EAGER = int(settings.get("orm_max_eager", DEFAULT_MAX_EAGER))
    MAX_LAZY = int(settings.get("orm_max_lazy_per_method", DEFAULT_MAX_LAZY))
    orm_stats.TOP_REASONS = int(settings.get("orm_top_reasons", orm_stats.DEFAULT_TOP_REASONS))
    orm_stats.REASON_EXAMPLES = int(settings.get("orm_reason_examples", orm_stats.DEFAULT_REASON_EXAMPLES))


def extend(root: Path, repo, rules, sites: list[RawSite], files: list[str] | None = None) -> list[RawSite]:
    """Called at the end of java.extract. Returns the sites, with JPQL translated and the ORM sites added."""
    STATS.clear()
    TABLES.clear()
    ctx = Ctx(root, repo, rules)
    not_jpql: set[int] = set()
    try:
        from . import orm_jdbi
        not_jpql = orm_jdbi.prepare(ctx, sites, STATS)
    except Exception:
        pass
    ctx.not_jpql = not_jpql
    steps = [("mapping", lambda: build_model(ctx)), ("repositories", lambda: find_repositories(ctx))]
    for _name, step in steps:
        try:
            step()
        except Exception:
            pass
    if ctx.model.by_name:
        from . import orm_spring_calls
        for step in (lambda: translate_jpql_sites(ctx, sites), lambda: repository_methods(ctx), lambda: call_sites(ctx),
                     lambda: orm_spring_calls.extend(ctx, sites, CRUD_METHODS, STATS), lambda: lazy_in_loops(ctx)):
            try:
                step()
            except RecursionError:
                continue
        try:
            TABLES.extend(ctx.model.tables())
        except Exception:
            pass
    else:
        for s in sites:
            if s.engine_hint == "jpql" and s.sql is not None and id(s) not in not_jpql:
                STATS.seen("jpa", s.is_test)
                STATS.miss("jpa", "no entity mapping in the repository", s.file, s.line, s.is_test)
    for modname in ("orm_jooq", "orm_querydsl", "orm_jdbi", "orm_mybatis"):
        try:
            mod = __import__(f"codecop.discover.{modname}", fromlist=["extend"])
        except ImportError:
            continue
        try:
            sites = mod.extend(ctx, sites, STATS)
        except RecursionError:
            continue
    return sites + ctx.out


def summary_extras() -> dict:
    return STATS.summary()


def tables() -> list:
    out = list(TABLES)
    TABLES.clear()
    return out
