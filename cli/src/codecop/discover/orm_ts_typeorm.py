"""TypeORM repository and entity-manager calls, and simple `createQueryBuilder` chains, as SQL sites.

Entities are read from their decorators: `@Entity` (table, schema), the column decorators (`name`), the relation
decorators with `@JoinColumn` / `@JoinTable`, `@DeleteDateColumn` (soft delete), and columns inherited from a base
class. A call is tied to its entity through the repository's type (`Repository<User>` on a constructor
parameter, a field, a function parameter or a variable), `getRepository(User)`, `manager.find(User, ...)` or the
entity class itself (`User.find`).

`find*` with `relations` is written as TypeORM runs it by default: one statement with LEFT JOINs. `save`,
`remove` and `softRemove` decide between statements at run time (they read the row first) and are counted, not
written.
"""

from __future__ import annotations

import os
import re

from tree_sitter import Node, Parser

from . import orm_ts as o
from .orm_ts import as_object, mark, mark_node, txt, unwrap
from .orm_ts_schema import climb, spine

NAME = "typeorm"
FINDS = {"find", "findBy", "findOne", "findOneBy", "findOneOrFail", "findOneByOrFail", "findAndCount", "findAndCountBy",
         "count", "countBy", "exists", "exist", "existsBy", "sum", "average", "minimum", "maximum"}
WRITES = {"insert", "update", "delete", "softDelete", "restore", "upsert", "increment", "decrement"}
RUN_TIME = {"save": "save: TypeORM reads the row, then inserts or updates (decided at run time)",
            "remove": "remove: the entity object decides the DELETE at run time",
            "softRemove": "softRemove: the entity object decides the UPDATE at run time",
            "recover": "recover: the entity object decides the UPDATE at run time"}
METHODS = FINDS | WRITES | set(RUN_TIME)
BY = {"findBy", "findOneBy", "findOneByOrFail", "findAndCountBy", "countBy", "existsBy"}
COLUMN_DECORATORS = {"Column", "PrimaryColumn", "PrimaryGeneratedColumn", "CreateDateColumn", "UpdateDateColumn",
                     "DeleteDateColumn", "VersionColumn", "ObjectIdColumn", "ViewColumn"}
RELATION_DECORATORS = {"ManyToOne", "OneToOne", "OneToMany", "ManyToMany"}
RECEIVER = re.compile(r"[rR]epository|[rR]epo\b|[mM]anager|\bem\b|queryRunner|[dD]ataSource", re.I)
PRE = re.compile(rb"\.\s*(?:find|findBy|findOne|findOneBy|findOneOrFail|findOneByOrFail|findAndCount|findAndCountBy|count|countBy|"
                 rb"exists|exist|existsBy|insert|update|delete|softDelete|restore|upsert|increment|decrement|save|remove|"
                 rb"softRemove|createQueryBuilder)\s*[(<]")
REPO_TYPE = re.compile(r"\b(\w*Repository)\s*<\s*([A-Za-z_][\w$]*)")
PLAIN_REPOS = {"Repository", "TreeRepository", "MongoRepository"}
OPERATORS = {"LessThan": "<", "LessThanOrEqual": "<=", "MoreThan": ">", "MoreThanOrEqual": ">=", "Equal": "="}
QB_TERMINAL = {"getMany", "getOne", "getOneOrFail", "getRawMany", "getRawOne", "getManyAndCount", "getCount", "execute",
               "getExists", "stream", "getRawAndEntities", "getSql", "getQuery", "getQueryAndParameters"}


_STRATEGY_CLASS = re.compile(r"class\s+([A-Za-z_][\w$]*)\s+extends\s+(?:\w+\.)?DefaultNamingStrategy\b")
_STRATEGY_USE = re.compile(r"namingStrategy\s*:\s*new\s+(?:\w+\.)?([A-Za-z_][\w$]*)")


def _snake(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", name).lower()


class Naming:
    """The DataSource's naming strategy: typeorm-naming-strategies' SnakeNamingStrategy, or a class of the repository that
    extends DefaultNamingStrategy with snakeCase. With it, columns named after their property and default join columns
    are snake_case (a name given in the decorator is kept)."""

    def __init__(self):
        self.snake_classes = {"SnakeNamingStrategy"}
        self.used: set[str] = set()

    def add(self, src: bytes) -> None:
        if b"NamingStrategy" not in src:
            return
        text = src.decode("utf-8", "replace")
        for m in _STRATEGY_CLASS.finditer(text):
            if "snakeCase(" in text[m.end():m.end() + 4000]:
                self.snake_classes.add(m.group(1))
        self.used |= set(_STRATEGY_USE.findall(text))

    @property
    def snake(self) -> bool:
        return bool(self.used & self.snake_classes)


class Entity:
    def __init__(self, cls: str, rel: str):
        self.cls, self.rel = cls, rel
        self.table = ""
        self.schema = ""
        self.is_entity = False
        self.base = ""
        self.columns: dict[str, str] = {}       # property -> column
        self.named: set[str] = set()            # properties whose column name is given (`name:`): no naming strategy
        self.pk: list[str] = []
        self.deleted_at = ""                    # property of the @DeleteDateColumn
        self.relations: dict[str, dict] = {}    # property -> {kind, target, join_column, inverse, join_table}


def read_entities(rel: str, src: bytes) -> list[Entity]:
    from .typescript import call_args, language_for, object_pairs

    def dec_parts(dec: Node) -> tuple[str, list[Node], dict[str, Node]]:
        inner = dec.named_children[0] if dec.named_children else None
        if inner is None:
            return "", [], {}
        if inner.type != "call_expression":
            return txt(inner), [], {}
        args = [unwrap(a) for a in call_args(inner)]
        kw: dict[str, Node] = {}
        for a in args:
            if a is not None and a.type == "object":
                kw.update(object_pairs(a))
        return txt(inner.child_by_field_name("function")), [a for a in args if a is not None], kw

    def decorators(node: Node) -> list[Node]:
        out = [c for c in node.children if c.type == "decorator"]
        prev = node.prev_named_sibling
        while prev is not None and prev.type in ("decorator", "comment"):
            if prev.type == "decorator":
                out.append(prev)
            prev = prev.prev_named_sibling
        return out

    def target_of(args: list[Node]) -> str:
        """`() => User`, `(type) => User`, `"User"`, `User`."""
        if not args:
            return ""
        a = args[0]
        s = o.string_value(a)
        if s is not None:
            return s
        body = o.callback_body(a)
        return txt(body if body is not None else a).split(".")[-1].strip()

    tree = Parser(language_for(rel)).parse(src)
    out: list[Entity] = []
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        if node.type not in ("class_declaration", "abstract_class_declaration"):
            if node.type in ("program", "export_statement", "statement_block"):
                stack.extend(node.children)
            continue
        ent = Entity(txt(node.child_by_field_name("name")), rel)
        decs = [c for c in node.children if c.type == "decorator"]
        if node.parent is not None and node.parent.type == "export_statement":
            decs += [c for c in node.parent.children if c.type == "decorator"]
        for d in decs:
            name, args, kw = dec_parts(d)
            if name in ("Entity", "ViewEntity", "ChildEntity"):
                ent.is_entity = True
                tname = o.string_value(args[0]) if args and args[0].type in ("string", "template_string") else o.string_value(kw.get("name"))
                ent.table = tname or ""
                ent.schema = o.string_value(kw.get("schema")) or ""
        for c in node.children:
            if c.type == "class_heritage":
                m = re.search(r"extends\s+([A-Za-z_][\w$]*)", txt(c))
                ent.base = m.group(1) if m else ""
        body = node.child_by_field_name("body")
        for member in (body.named_children if body is not None else ()):
            if member.type != "public_field_definition":
                continue
            prop = txt(member.child_by_field_name("name"))
            relation, join_column, join_table = None, None, None
            for d in decorators(member):
                name, dargs, dkw = dec_parts(d)
                if name in COLUMN_DECORATORS:
                    ent.columns[prop] = o.string_value(dkw.get("name")) or prop
                    if o.string_value(dkw.get("name")):
                        ent.named.add(prop)
                    if name.startswith("Primary") or txt(dkw.get("primary")) == "true":
                        ent.pk.append(prop)
                    if name == "DeleteDateColumn":
                        ent.deleted_at = prop
                elif name in RELATION_DECORATORS:
                    inverse = ""
                    for a in dargs[1:]:
                        b = o.callback_body(a)
                        if b is not None and b.type == "member_expression":
                            inverse = txt(b.child_by_field_name("property"))
                    relation = {"kind": name, "target": target_of(dargs), "inverse": inverse}
                elif name == "JoinColumn":
                    join_column = {"name": o.string_value(dkw.get("name")) or "",
                                   "referenced": o.string_value(dkw.get("referencedColumnName")) or ""}
                elif name == "JoinTable":
                    jc = as_object(None, dkw.get("joinColumn"), None) if dkw.get("joinColumn") is not None else None
                    ic = as_object(None, dkw.get("inverseJoinColumn"), None) if dkw.get("inverseJoinColumn") is not None else None
                    join_table = {"name": o.string_value(dkw.get("name")) or "",
                                  "own": o.string_value(jc.get("name")) if jc and jc.get("name") is not None else "",
                                  "other": o.string_value(ic.get("name")) if ic and ic.get("name") is not None else ""}
            if relation is not None:
                relation["join_column"] = join_column
                relation["join_table"] = join_table
                ent.relations[prop] = relation
        if ent.is_entity or ent.columns or ent.relations:
            out.append(ent)
    return out


class Library:
    name = NAME

    def __init__(self, ctx, root, files, stats):
        self.ctx, self.stats = ctx, stats
        self.active = True
        self.by_class: dict[str, list[Entity]] = {}
        self._deps_ok: dict[int, bool] = {}
        self.naming = Naming()

    def wants(self, rel: str, src: bytes, deps) -> bool:
        self.naming.add(src)
        if b"@Entity(" in src or b"Column(" in src and b"typeorm" in src:
            try:
                for e in read_entities(rel, src):
                    self.by_class.setdefault(e.cls, []).append(e)
            except Exception:
                pass
        if not ("typeorm" in deps or "@nestjs/typeorm" in deps or b"typeorm" in src):
            return False
        return bool(PRE.search(src))

    @property
    def snake(self) -> bool:
        return self.naming.snake

    def prepare(self, wanted) -> None:
        if self.snake:
            for ents in self.by_class.values():
                for e in ents:
                    e.columns = {p: (c if p in e.named else _snake(p)) for p, c in e.columns.items()}
        # columns and relations inherited from base classes
        def fill(e: Entity, seen: set) -> None:
            if not e.base or e.cls in seen:
                return
            seen.add(e.cls)
            for base in self.by_class.get(e.base, [])[:1]:
                fill(base, seen)
                e.columns = {**base.columns, **e.columns}
                e.relations = {**base.relations, **e.relations}
                e.pk = e.pk or list(base.pk)
                e.deleted_at = e.deleted_at or base.deleted_at
        for ents in self.by_class.values():
            for e in ents:
                fill(e, set())
        for ents in self.by_class.values():
            for e in ents:
                if e.is_entity and not e.table:
                    e.table = _snake(e.cls)

    def entity(self, name: str, rel: str) -> Entity | None:
        cands = [e for e in self.by_class.get(name, []) if e.is_entity]
        if len(cands) == 1:
            return cands[0]
        if cands:
            d = os.path.dirname(rel)
            near = [e for e in cands if os.path.dirname(e.rel) == d]
            return near[0] if len(near) == 1 else None
        return None

    # -- which entity a receiver stands for --------------------------------------------------
    def entity_name(self, f, recv: Node | None, call: Node, depth: int = 0) -> str | None:
        recv = unwrap(recv)
        if recv is None or depth > 4:
            return None
        if recv.type == "call_expression":          # x.getRepository(User) / getRepository(User) / x.withRepository(...)
            fn = unwrap(recv.child_by_field_name("function"))
            name = txt(fn.child_by_field_name("property")) if fn is not None and fn.type == "member_expression" else txt(fn)
            args = recv.child_by_field_name("arguments")
            first = unwrap(args.named_children[0]) if args is not None and args.type == "arguments" and args.named_children else None
            if name in ("getRepository", "getTreeRepository", "getMongoRepository", "getCustomRepository") and first is not None:
                return txt(first) if first.type == "identifier" else None
            if name == "extend" and fn is not None and fn.type == "member_expression":
                return self.entity_name(f, fn.child_by_field_name("object"), call, depth + 1)
            return None
        if recv.type == "member_expression" and txt(recv.child_by_field_name("object")) == "this":
            prop = txt(recv.child_by_field_name("property"))
            cls = f._enclosing(call, ("class_declaration", "class", "abstract_class_declaration"))
            if cls is None:
                return None
            body = cls.child_by_field_name("body")
            for member in (body.named_children if body is not None else ()):
                if member.type == "method_definition" and txt(member.child_by_field_name("name")) == "constructor":
                    params = member.child_by_field_name("parameters")
                    for p in (params.named_children if params is not None else ()):
                        pat = p.child_by_field_name("pattern")
                        if pat is not None and txt(pat) == prop:
                            return self._typed(txt(p.child_by_field_name("type")))
                elif member.type == "public_field_definition" and txt(member.child_by_field_name("name")) == prop:
                    got = self._typed(txt(member.child_by_field_name("type")))
                    if got:
                        return got
                    value = member.child_by_field_name("value")
                    return self.entity_name(f, value, call, depth + 1) if value is not None else None
            return None
        if recv.type == "identifier":
            name = txt(recv)
            if self.by_class.get(name) and any(e.is_entity for e in self.by_class[name]):
                return name             # active record: User.find(...)
            for func in f._scopes(call):
                params = func.child_by_field_name("parameters")
                for p in (params.named_children if params is not None else ()):
                    pat = p.child_by_field_name("pattern")
                    if pat is not None and txt(pat) == name:
                        return self._typed(txt(p.child_by_field_name("type")))
            try:
                decl = f._decl(name, call)
            except Exception:
                decl = None
            if decl is not None and decl[0].type == "variable_declarator":
                got = self._typed(txt(decl[0].child_by_field_name("type")))
                if got:
                    return got
                return self.entity_name(f, decl[0].child_by_field_name("value"), call, depth + 1)
        return None

    def _typed(self, type_text: str) -> str | None:
        """The entity of `Repository<User>`; a project's own `XRepository<User>` wrapper is remembered as one."""
        m = REPO_TYPE.search(type_text)
        if not m:
            return None
        if m.group(1) not in PLAIN_REPOS:
            self.wrapper = m.group(1)
        return m.group(2)

    def sites(self, f) -> list:
        out = []
        qb_roots = []
        for call in f.calls:
            fn = unwrap(call.child_by_field_name("function"))
            if fn is None or fn.type != "member_expression":
                continue
            method = txt(fn.child_by_field_name("property"))
            args_node = call.child_by_field_name("arguments")
            if args_node is None or args_node.type != "arguments":
                continue
            if method == "createQueryBuilder":
                qb_roots.append(call)
                continue
            if method not in METHODS:
                continue
            recv = unwrap(fn.child_by_field_name("object"))
            recv_text = txt(recv)
            if "createQueryBuilder" in recv_text and any(s[0] == "createQueryBuilder" for s in spine(recv)[1]):
                continue                # .update() / .delete() / .insert() of a query builder: read with its chain below
            args = [a for a in args_node.named_children if a.type != "comment"]
            self.wrapper = ""
            ent_name = self.entity_name(f, recv, call)
            wrapper = self.wrapper
            manager = False
            if ent_name is None and args and unwrap(args[0]) is not None and unwrap(args[0]).type == "identifier" \
                    and self.by_class.get(txt(unwrap(args[0]))) and re.search(r"[mM]anager|\bem\b|queryRunner|[dD]ataSource|\btx\b|trx", recv_text):
                ent_name, args, manager = txt(unwrap(args[0])), args[1:], True       # manager.find(User, {...})
            if ent_name is None and not RECEIVER.search(recv_text.split("(")[0][-60:]):
                continue                # not a repository by anything that can be seen: not counted
            self.stats.see(NAME, f.test)
            line = call.start_point[0] + 1
            if method in RUN_TIME:
                self.stats.miss(NAME, f.test, RUN_TIME[method], f.rel, line)
                continue
            if ent_name is None:
                self.stats.miss(NAME, f.test, "the repository's entity type is not visible here", f.rel, line)
                continue
            ent = self.entity(ent_name, f.rel)
            if ent is None:
                reason = "entity is not a static @Entity (tables built at run time)" if not self.by_class.get(ent_name) \
                    else "entity name is defined more than once"
                self.stats.miss(NAME, f.test, reason, f.rel, line)
                continue
            try:
                made = Call(self, f, call, ent, method, args, txt(fn), wrapper).run()
            except Exception as e:
                if os.environ.get("CODECOP_ORM_DEBUG"):
                    raise
                self.stats.miss(NAME, f.test, f"internal error ({type(e).__name__})", f.rel, line)
                continue
            if not made:
                self.stats.miss(NAME, f.test, "arguments could not be read", f.rel, line)
                continue
            self.stats.ok(NAME, f.test, len(made))
            out.extend(made)
        for call in qb_roots:
            self.stats.see(NAME, f.test)
            line = call.start_point[0] + 1
            try:
                site = Builder(self, f, call).run()
            except Skip as e:
                self.stats.miss(NAME, f.test, str(e), f.rel, line)
                continue
            except Exception as e:
                if os.environ.get("CODECOP_ORM_DEBUG"):
                    raise
                self.stats.miss(NAME, f.test, f"internal error ({type(e).__name__})", f.rel, line)
                continue
            self.stats.ok(NAME, f.test, 1)
            out.append(site)
        return out


class Skip(Exception):
    pass


class Base:
    """What repository calls and query builders share: names, where objects."""

    lib: Library
    f: object
    engine: str
    notes: list[str]
    level: int

    def q(self, name: str) -> str:
        return o.quote(self.engine, name)

    def table(self, ent: Entity) -> str:
        return (self.q(ent.schema) + "." if ent.schema and ent.schema != "public" else "") + self.q(ent.table)

    def lower(self, level: int, note: str) -> None:
        self.level = min(self.level, level)
        if note not in self.notes:
            self.notes.append(note)

    def col(self, ref: str | None, ent: Entity, prop: str) -> str:
        column = ent.columns.get(prop)
        if column is None:
            rel = ent.relations.get(prop)
            if rel is not None and rel["kind"] in ("ManyToOne", "OneToOne"):
                column = self.fk(ent, prop)
            else:
                self.lower(1, f"`{prop}` is not a column of {ent.cls}")
                return mark(prop)
        return f"{ref}.{self.q(column)}" if ref else self.q(column)

    def fk(self, ent: Entity, prop: str) -> str:
        rel = ent.relations[prop]
        jc = rel.get("join_column") or {}
        if jc.get("name"):
            return jc["name"]
        return _snake(f"{prop}_{jc.get('referenced') or 'id'}") if self.lib.snake else prop + "Id"

    def target(self, ent: Entity, prop: str) -> Entity | None:
        rel = ent.relations.get(prop)
        return self.lib.entity(rel["target"], ent.rel) if rel else None

    def join_on(self, ent: Entity, ref: str, prop: str, alias: str) -> tuple[str, Entity] | None:
        """(`JOIN ... ON ...` text without the join keyword, target entity) for a relation of `ent`."""
        rel = ent.relations.get(prop)
        target = self.target(ent, prop)
        if rel is None or target is None:
            return None
        a = self.q(alias)
        tpk = target.columns.get(target.pk[0], target.pk[0]) if target.pk else "id"
        opk = ent.columns.get(ent.pk[0], ent.pk[0]) if ent.pk else "id"
        if rel["kind"] == "ManyToOne" or (rel["kind"] == "OneToOne" and rel.get("join_column") is not None):
            ref_col = (rel.get("join_column") or {}).get("referenced") or tpk
            return f"{self.table(target)} AS {a} ON {a}.{self.q(target.columns.get(ref_col, ref_col))} = {ref}.{self.q(self.fk(ent, prop))}", target
        if rel["kind"] in ("OneToMany", "OneToOne"):
            inv = rel.get("inverse")
            if not inv or inv not in target.relations:
                return None
            return f"{self.table(target)} AS {a} ON {a}.{self.q(self.fk(target, inv))} = {ref}.{self.q(opk)}", target
        jt = rel.get("join_table")
        if rel["kind"] == "ManyToMany" and jt is not None and jt.get("name") and jt.get("own") and jt.get("other"):
            j = self.q(alias + "_join")
            return (f"{self.q(jt['name'])} AS {j} ON {j}.{self.q(jt['own'])} = {ref}.{self.q(opk)} "
                    f"LEFT JOIN {self.table(target)} AS {a} ON {a}.{self.q(tpk)} = {j}.{self.q(jt['other'])}"), target
        return None

    def op_value(self, colref: str, v: Node) -> str:
        """`column <operator> value` for a where value: a literal, an expression, or a find operator call."""
        uv = unwrap(v)
        if uv is None or o.is_undefined(uv):
            return ""
        lit = o.literal(uv)
        if lit == "NULL":
            return f"{colref} IS NULL"
        if lit is not None:
            return f"{colref} = {lit}"
        if uv.type == "call_expression":
            fn = unwrap(uv.child_by_field_name("function"))
            name = txt(fn) if fn is not None and fn.type == "identifier" else ""
            a = uv.child_by_field_name("arguments")
            args = [x for x in a.named_children if x.type != "comment"] if a is not None and a.type == "arguments" else []
            if name == "IsNull":
                return f"{colref} IS NULL"
            if name == "In" and args:
                return f"{colref} IN ({o.in_list(args[0])})"
            if name == "Not" and args:
                inner = self.op_value(colref, args[0])
                if inner.endswith(" IS NULL"):
                    return f"{colref} IS NOT NULL"
                m = re.match(re.escape(colref) + r" = (.+)$", inner)
                return f"{colref} <> {m.group(1)}" if m else f"NOT ({inner})"
            if name in OPERATORS and args:
                return f"{colref} {OPERATORS[name]} {o.value(args[0])}"
            if name in ("Like", "ILike") and args:
                return f"{colref} {'ILIKE' if name == 'ILike' and self.engine != 'mysql' else 'LIKE'} {o.value(args[0])}"
            if name == "Between" and len(args) == 2:
                return f"{colref} BETWEEN {o.value(args[0])} AND {o.value(args[1])}"
            if name == "Any" and args:
                return f"{colref} = ANY({o.value(args[0])})"
            if name == "ArrayContains" and args:
                return f"{colref} @> {o.value(args[0])}"
            if name == "ArrayOverlap" and args:
                return f"{colref} && {o.value(args[0])}"
            if name == "And" and args:
                return " AND ".join(p for p in (self.op_value(colref, x) for x in args) if p)
            if name in ("Raw", "Or"):
                return mark(f"{colref} {txt(uv)}")
        return f"{colref} = {mark_node(uv)}"


class Call(Base):
    def __init__(self, lib: Library, f, call: Node, ent: Entity, method: str, args: list[Node], sink: str, wrapper: str = ""):
        self.lib, self.f, self.call, self.ent, self.method, self.args, self.sink = lib, f, call, ent, method, args, sink
        self.engine = o.engine_of(f)
        self.notes: list[str] = []
        self.level = 2
        self.scope: list[str] = []
        self.scope_column: tuple[str, str] | None = None     # (column, value) a wrapper's leading argument stands for
        # a project's own repository wrapper (`TenantRepository<User>`) that takes a scope before the usual arguments
        lead = unwrap(args[0]) if args else None
        if wrapper and lead is not None and lead.type in ("identifier", "member_expression") and (
                len(args) > 1 or method in FINDS - BY - {"sum", "average", "minimum", "maximum"}):
            parts = txt(lead).split(".")
            name = parts[-1]
            if len(parts) > 1 and name in ("id", "uuid"):      # `workspace.id` stands for the workspace's id, not this table's
                name = parts[-2] + name[0].upper() + name[1:]
            self.args = args[1:]
            if name in ent.columns:
                self.scope.append(f"{self.q(ent.columns[name])} = {mark_node(lead)}")
                self.scope_column = (self.q(ent.columns[name]), mark_node(lead))
                what = "set" if method in ("insert", "upsert") else "filter"
                self.lower(1, f"`{wrapper}` is the project's wrapper: its leading argument `{txt(lead)}` is taken to {what} the column of that name")
            else:
                self.scope.append(mark(f"scope: {txt(lead)}"))
                self.lower(1, f"`{wrapper}` is the project's wrapper: what it does with its leading argument `{txt(lead)}` is not known")
        elif wrapper:
            self.lower(1, f"`{wrapper}` is the project's wrapper around a repository: taken to pass its arguments on unchanged")
        self.joins: list[str] = []
        self.join_cols: list[str] = []
        self.aliases: dict[str, tuple[str, Entity]] = {}
        self.ref = ""

    def obj(self, node):
        return as_object(self.f, node, self.call)

    def joined(self, ent: Entity, ref: str, path: str, prop: str, select: bool) -> tuple[str, Entity] | None:
        key = f"{path}.{prop}"
        if key in self.aliases:
            return self.aliases[key]
        alias = (path + "__" + prop).replace(".", "_")
        got = self.join_on(ent, ref, prop, alias)
        if got is None:
            self.lower(1, f"relation {ent.cls}.{prop} could not be read from the entity")
            return None
        self.joins.append(f" LEFT JOIN {got[0]}")
        self.aliases[key] = (self.q(alias), got[1])
        if select:
            self.join_cols += [f"{self.q(alias)}.{self.q(c)}" for c in got[1].columns.values()]
        return self.aliases[key]

    def where(self, node: Node | None, ent: Entity, ref: str | None, path: str) -> str:
        node = unwrap(node)
        if node is None or o.is_undefined(node):
            return ""
        items = o.array_items(node)
        if items is not None:           # an array of conditions is OR
            parts = [p for p in (self.where(i, ent, ref, path) for i in items) if p]
            return "(" + " OR ".join(f"({p})" for p in parts) + ")" if parts else ""
        obj = self.obj(node)
        if obj is None:
            return mark_node(node)
        preds = []
        for k, v in obj.entries:
            uv = unwrap(v)
            if k in ent.relations and uv is not None and uv.type in ("object", "identifier") and self.obj(uv) is not None:
                self.need_ref = True
                base = ref or self.q(ent.cls)
                got = self.joined(ent, base, path, k, select=False)
                if got is None:
                    preds.append(mark(f"{k}: {txt(uv)}"))
                else:
                    p = self.where(uv, got[1], got[0], f"{path}.{k}")
                    preds.append(p)
                continue
            preds.append(self.op_value(self.col(ref, ent, k), v))
        preds += [mark(e) for e in obj.extra]
        preds += [mark("optional: " + text) for _k, _v, text in obj.maybe]
        return " AND ".join(p for p in preds if p)

    def relations(self, node: Node | None, ent: Entity, ref: str, path: str) -> None:
        node = unwrap(node)
        if node is None:
            return
        items = o.array_items(node)
        if items is not None:
            for it in items:
                s = o.string_value(it)
                if s is None:
                    self.lower(1, f"a relation is named at run time: {mark_node(it)}")
                    continue
                cur_ent, cur_ref, cur_path = ent, ref, path
                for part in s.split("."):
                    got = self.joined(cur_ent, cur_ref, cur_path, part, select=True)
                    if got is None:
                        break
                    cur_ref, cur_ent, cur_path = got[0], got[1], f"{cur_path}.{part}"
            return
        obj = self.obj(node)
        if obj is None:
            self.lower(1, f"relations decided at run time: {mark_node(node)}")
            return
        for k, v in obj.entries:
            if txt(unwrap(v)) == "false":
                continue
            got = self.joined(ent, ref, path, k, select=True)
            uv = unwrap(v)
            if got is not None and uv is not None and uv.type == "object":
                self.relations(uv, got[1], got[0], f"{path}.{k}")

    def select_cols(self, node: Node | None, ent: Entity, ref: str | None) -> list[str]:
        node = unwrap(node)
        names: list[str] | None = None
        if node is not None:
            items = o.array_items(node)
            if items is not None:
                names = [s for s in (o.string_value(i) for i in items) if s]
            else:
                obj = self.obj(node)
                if obj is not None:
                    names = [k for k, v in obj.entries if k in ent.columns and txt(unwrap(v)) != "false"]
                else:
                    return [mark_node(node)]
        if names is None:
            names = list(ent.columns)
        return [self.col(ref, ent, n) for n in names] or ["1"]

    def order(self, node: Node | None, ent: Entity, ref: str | None) -> list[str]:
        obj = self.obj(node)
        if obj is None:
            return [mark_node(node)] if node is not None else []
        out = []
        for k, v in obj.entries:
            uv = unwrap(v)
            if k not in ent.columns:
                out.append(mark(f"{k}: {txt(uv)}"))
                continue
            d = o.string_value(uv)
            sub = self.obj(uv) if uv is not None and uv.type == "object" else None
            if sub is not None:
                d = o.string_value(sub.get("direction"))
            elif d is None and uv is not None and uv.type != "number":
                self.notes.append(f"sort direction of {k} decided at run time: {mark_node(uv)}")
            desc = (d or "").upper() == "DESC" or txt(uv) == "-1"
            out.append(self.col(ref, ent, k) + (" DESC" if desc else ""))
        return out

    def criteria(self, node: Node | None) -> str:
        """The WHERE of update / delete: an id, a list of ids, or a where object."""
        ent = self.ent
        node = unwrap(node)
        if node is None:
            return ""
        pk = self.q(ent.columns.get(ent.pk[0], ent.pk[0])) if ent.pk else self.q("id")
        if node.type in ("string", "number", "template_string"):
            return f"{pk} = {o.value(node)}"
        if node.type == "array":
            return f"{pk} IN ({o.in_list(node)})"
        obj = self.obj(node)
        if obj is not None:
            return self.where(node, ent, None, ent.cls)
        if node.type in ("identifier", "member_expression"):
            last = txt(node).split(".")[-1]
            if re.search(r"(?:^id|Id|_id|^uuid|Uuid)$", last):
                self.lower(1, f"the criteria `{txt(node)}` is taken to be the primary key value, by its name")
                return f"{pk} = {mark_node(node)}"
            if re.search(r"(?:^ids|Ids|_ids)$", last):
                self.lower(1, f"the criteria `{txt(node)}` is taken to be a list of primary key values, by its name")
                return f"{pk} IN ({mark_node(node)})"
            self.lower(1, "the criteria is a value built elsewhere: an id, a list of ids or a where object")
            return mark("criteria: " + txt(node))
        return mark_node(node)

    def soft(self, w: str, options) -> str:
        ent = self.ent
        if ent.deleted_at and not (options is not None and options.get("withDeleted") is not None and txt(unwrap(options.get("withDeleted"))) != "false"):
            ref = self.ref + "." if self.ref else ""
            return (w + " AND " if w else "") + f"{ref}{self.q(ent.columns[ent.deleted_at])} IS NULL"
        return w

    def run(self) -> list:
        ent, m = self.ent, self.method
        tbl = self.table(ent)
        arg = self.args[0] if self.args else None
        sites = []
        if m in FINDS:
            options = None
            where_node = None
            if m in BY:
                where_node = arg
            elif m in ("sum", "average", "minimum", "maximum"):
                where_node = self.args[1] if len(self.args) > 1 else None
            elif arg is not None:
                options = self.obj(arg)
                if options is None:
                    self.lower(1, "the options are built elsewhere: only the table and the operation are known")
                    cols = ", ".join(self.q(c) for c in ent.columns.values()) or "*"
                    head = "COUNT(*)" if m.startswith("count") else cols
                    return [self.site(f"SELECT {head} FROM {tbl} {mark_node(arg)}", arg)]
                where_node = options.get("where")
            self.need_ref = False
            rel_node = options.get("relations") if options is not None else None

            def build(ref: str | None) -> tuple[str, str, list[str], list[str]]:
                self.joins, self.join_cols, self.aliases = [], [], {}
                if rel_node is not None:
                    self.relations(rel_node, ent, ref or self.q(ent.cls), ent.cls)
                w = self.where(where_node, ent, ref, ent.cls)
                cols = self.select_cols(options.get("select") if options is not None else None, ent, ref)
                order = self.order(options.get("order"), ent, ref) if options is not None and options.get("order") is not None else []
                return w, "".join(self.joins), cols + self.join_cols, order

            keep = (list(self.notes), self.level)
            w, joins, cols, order = build(None)
            if joins or self.need_ref:
                self.notes, self.level = keep[0], keep[1]
                self.ref = self.q(ent.cls)
                w, joins, cols, order = build(self.ref)
                tbl = f"{tbl} AS {self.ref}"
            w = " AND ".join([(self.ref + "." if self.ref else "") + s if not s.startswith("«") else s for s in self.scope] + ([w] if w else []))
            w = self.soft(w, options)
            if options is not None and (options.extra or options.maybe):
                extra = list(options.extra) + [t for _k, _v, t in options.maybe]
                self.notes.append("options spread in at run time may add filters, relations, ordering or paging")
                w = " AND ".join(([w] if w else []) + [mark(e) for e in extra])
            where = f" WHERE {w}" if w else ""
            tail = (" ORDER BY " + ", ".join(order)) if order else ""
            take = options.get("take") if options is not None else None
            skip = options.get("skip") if options is not None else None
            limit = ""
            if take is not None and not o.is_undefined(take):
                limit += f" LIMIT {o.value(take)}"
            elif m.startswith("findOne"):
                limit += " LIMIT 1"
            if skip is not None and not o.is_undefined(skip):
                limit += f" OFFSET {o.value(skip)}"
            if joins and (take is not None or skip is not None):
                self.notes.append("with take / skip and joined relations TypeORM first selects the distinct ids, then the rows")
            if joins:
                self.notes.append("relations are loaded by LEFT JOINs in this statement")
            count_sql = f"SELECT COUNT(1) FROM {tbl}{joins}{where}"
            if m in ("count", "countBy"):
                return [self.site(count_sql, arg)]
            if m in ("exists", "exist", "existsBy"):
                return [self.site(f"SELECT 1 FROM {tbl}{joins}{where} LIMIT 1", arg)]
            if m in ("sum", "average", "minimum", "maximum"):
                fn = {"sum": "SUM", "average": "AVG", "minimum": "MIN", "maximum": "MAX"}[m]
                prop = o.string_value(arg)
                c = self.col(None, ent, prop) if prop else mark_node(arg)
                return [self.site(f"SELECT {fn}({c}) FROM {tbl}{where}", arg)]
            sites.append(self.site(f"SELECT {', '.join(cols)} FROM {tbl}{joins}{where}{tail}{limit}", arg))
            if m.startswith("findAndCount"):
                sites.append(self.site(count_sql, arg, extra="findAndCount: the second statement counts the rows"))
            return sites
        if m == "insert":
            ua = unwrap(arg)
            rows = o.array_items(ua)
            first = rows[0] if rows else ua
            obj = self.obj(first) if first is not None else None
            if obj is None or not (obj.entries or obj.extra):
                return [self.site(f"INSERT INTO {tbl} ({mark('columns of ' + txt(ua))}) VALUES ({mark_node(ua)})", arg)]
            names = [self.col(None, ent, k) for k, _ in obj.entries] + [mark(e) for e in obj.extra]
            vals = [o.value(v) for _, v in obj.entries] + [mark(e) for e in obj.extra]
            if self.scope_column is not None and self.scope_column[0] not in names:      # the wrapper writes its scope into the row
                names.append(self.scope_column[0])
                vals.append(self.scope_column[1])
            return [self.site(f"INSERT INTO {tbl} ({', '.join(names)}) VALUES ({', '.join(vals)})", arg)]
        if m == "upsert":
            ua = unwrap(arg)
            rows = o.array_items(ua)
            first = rows[0] if rows else ua
            obj = self.obj(first) if first is not None else None
            conflict_node = unwrap(self.args[1]) if len(self.args) > 1 else None
            cobj = self.obj(conflict_node) if conflict_node is not None and conflict_node.type == "object" else None
            paths = o.array_items(cobj.get("conflictPaths") if cobj is not None else conflict_node)
            keys = [self.col(None, ent, s) for s in (o.string_value(p) for p in (paths or [])) if s]
            target = ", ".join(keys) or mark("conflict paths")
            if obj is None or not obj.entries:
                ins = f"INSERT INTO {tbl} ({mark('columns of ' + txt(ua))}) VALUES ({mark_node(ua)})"
                sets = f"{mark('columns')} = {mark('EXCLUDED')}"
            else:
                names = [self.col(None, ent, k) for k, _ in obj.entries]
                vals = [o.value(v) for _, v in obj.entries]
                if self.scope_column is not None and self.scope_column[0] not in names:
                    names.append(self.scope_column[0])
                    vals.append(self.scope_column[1])
                ins = f"INSERT INTO {tbl} ({', '.join(names)}) VALUES ({', '.join(vals)})"
                sets = ", ".join(f"{n} = EXCLUDED.{n}" for n in names if n not in keys) or f"{names[0]} = EXCLUDED.{names[0]}"
            if self.engine == "mysql":
                sets = re.sub(r"EXCLUDED\.(`[^`]+`)", r"VALUES(\1)", sets)
                return [self.site(f"{ins} ON DUPLICATE KEY UPDATE {sets}", arg)]
            return [self.site(f"{ins} ON CONFLICT ({target}) DO UPDATE SET {sets}", arg)]
        arg = self.args[0] if self.args else None
        w = " AND ".join(self.scope + ([self.criteria(arg)] if arg is not None and self.criteria(arg) else []))
        if m in ("update", "increment", "decrement"):
            if m == "update":
                obj = self.obj(self.args[1]) if len(self.args) > 1 else None
                if obj is None:
                    part = unwrap(self.args[1]) if len(self.args) > 1 else None
                    sets = f"{mark('columns of ' + txt(part))} = {mark_node(part)}"
                else:
                    if obj.maybe:
                        self.notes.append("columns set under a condition: " + ", ".join(dict.fromkeys(k for k, _v, _t in obj.maybe)))
                    pairs = [f"{self.col(None, ent, k)} = {self._set_value(v)}"
                             for k, v in obj.entries + [(k, v) for k, v, _t in obj.maybe] if not o.is_undefined(v)]
                    pairs += [f"{mark(e)} = {mark(e)}" for e in obj.extra]
                    sets = ", ".join(pairs) or f"{mark('no column')} = {mark('no column')}"
            else:
                prop = o.string_value(self.args[1]) if len(self.args) > 1 else None
                c = self.col(None, ent, prop) if prop else mark("column")
                sets = f"{c} = {c} {'+' if m == 'increment' else '-'} {o.value(self.args[2]) if len(self.args) > 2 else '1'}"
            return [self.site(f"UPDATE {tbl} SET {sets}{' WHERE ' + w if w else ''}", arg)]
        if m == "delete":
            return [self.site(f"DELETE FROM {tbl}{' WHERE ' + w if w else ''}", arg)]
        if m in ("softDelete", "restore"):
            if not ent.deleted_at:
                self.lower(1, f"{ent.cls} has no @DeleteDateColumn that could be read")
                dcol = mark("delete date column")
            else:
                dcol = self.q(ent.columns[ent.deleted_at])
            if m == "softDelete":
                return [self.site(f"UPDATE {tbl} SET {dcol} = CURRENT_TIMESTAMP WHERE {(w + ' AND ') if w else ''}{dcol} IS NULL", arg)]
            return [self.site(f"UPDATE {tbl} SET {dcol} = NULL{' WHERE ' + w if w else ''}", arg)]
        return []

    def _set_value(self, v: Node) -> str:
        uv = unwrap(v)
        body = o.callback_body(uv)
        if body is not None:            # () => "counter + 1": raw SQL
            s = o.string_value(body)
            return s if s is not None else mark_node(body)
        return o.value(uv)

    def site(self, sql: str, arg: Node | None, extra: str | None = None):
        notes = ([extra] if extra else []) + self.notes
        return o.make_site(self.f, self.call, self.sink, self.engine, sql, arg, library=NAME, table=self.ent.table,
                           operation=self.method, confidence=o.CONFIDENCE[self.level], notes=notes)


class Builder(Base):
    """`repo.createQueryBuilder("u").leftJoinAndSelect("u.posts", "p").where("u.id = :id", { id }).getMany()`."""

    def __init__(self, lib: Library, f, root: Node):
        self.lib, self.f, self.root = lib, f, root
        self.engine = o.engine_of(f)
        self.notes: list[str] = []
        self.level = 2
        self.aliases: dict[str, Entity | None] = {}

    def text(self, s: str) -> str:
        """A SQL string of the builder: `alias.prop` -> `"alias"."column"`, `:name` -> «name»."""
        def swap(m: re.Match) -> str:
            alias, prop = m.group(1), m.group(2)
            ent = self.aliases.get(alias)
            if alias not in self.aliases:
                return m.group(0)
            column = ent.columns.get(prop, self.fk(ent, prop) if prop in ent.relations and ent.relations[prop]["kind"] in ("ManyToOne", "OneToOne") else prop) if ent else prop
            return f"{self.q(alias)}.{self.q(column)}"
        s = re.sub(r"(?<![\w\".])([A-Za-z_]\w*)\.([A-Za-z_]\w*)\b(?!\s*\()", swap, s)
        s = re.sub(r"\(\s*:\.\.\.(\w+)\s*\)", lambda m: "(" + mark(m.group(1)) + ")", s)
        s = re.sub(r":\.\.\.(\w+)", lambda m: mark(m.group(1)), s)
        s = re.sub(r"(?<![:\w]):([A-Za-z_]\w*)", lambda m: mark(m.group(1)), s)
        return " ".join(s.split())

    def string(self, node: Node | None) -> str | None:
        s = o.string_value(node)
        if s is not None:
            return s
        try:
            res = self.f.resolve(node, self.root, 0) if node is not None else None
        except Exception:
            res = None
        return res.text if res is not None and res.text else None

    def cond(self, args: list[Node]) -> str:
        if not args:
            return mark("?")
        first = unwrap(args[0])
        s = self.string(first) if first is not None and first.type in ("string", "template_string", "identifier") else None
        if s is not None and first.type != "identifier":
            return self.text(s)
        ent = self.aliases.get(self.main)
        obj = as_object(self.f, first, self.root) if first is not None else None
        if obj is not None and ent is not None:
            ref = self.q(self.main)
            preds = [self.op_value(self.col(ref, ent, k), v) for k, v in obj.entries] + [mark(e) for e in obj.extra]
            return " AND ".join(p for p in preds if p) or "TRUE"
        return mark_node(first)

    def run(self):
        top = climb(self.root)
        base, steps = spine(top)
        idx = next(i for i, s in enumerate(steps) if s[2].id == self.root.id)
        root_args, post = steps[idx][1], steps[idx + 1:]
        fn = unwrap(self.root.child_by_field_name("function"))
        recv = unwrap(fn.child_by_field_name("object"))
        ent_name = self.lib.entity_name(self.f, recv, self.root)
        alias = ""
        if root_args and unwrap(root_args[0]).type == "identifier" and self.lib.by_class.get(txt(unwrap(root_args[0]))):
            ent_name = txt(unwrap(root_args[0]))            # manager.createQueryBuilder(User, "u")
            alias = o.string_value(root_args[1]) if len(root_args) > 1 else ""
        elif root_args:
            alias = o.string_value(root_args[0]) or ""
        kind = "select"
        from_node = None
        for name, args, _c in post:
            if name in ("update", "delete", "insert", "softDelete", "restore"):
                kind = name
                if name == "update" and args and unwrap(args[0]).type == "identifier":
                    from_node = args[0]
            elif name in ("from", "into") and args:
                from_node = args[0]
                if len(args) > 1 and o.string_value(args[1]):
                    alias = o.string_value(args[1])
        raw_table = ""
        if from_node is not None:
            u = unwrap(from_node)
            if u.type == "identifier":
                ent_name = txt(u)
            elif o.string_value(u):
                raw_table, ent_name = o.string_value(u), None
            else:
                raise Skip("query builder: the table is chosen at run time")
        ent = self.lib.entity(ent_name, self.f.rel) if ent_name else None
        if ent is None and not raw_table:
            if ent_name and not self.lib.by_class.get(ent_name):
                raise Skip("entity is not a static @Entity (tables built at run time)")
            raise Skip("query builder: the entity is not visible here")
        self.main = alias or (ent.cls if ent else raw_table)
        self.aliases[self.main] = ent
        tbl = self.table(ent) if ent else o.qname(self.engine, raw_table)
        ref = self.q(self.main)
        cols: list[str] = []
        explicit = False
        joins: list[str] = []
        wheres: list[str] = []
        groups: list[str] = []
        havings: list[str] = []
        orders: list[str] = []
        sets: list[str] = []
        values: Node | None = None
        limit = offset = ""
        terminal = ""
        with_deleted = False
        returning = ""

        def select(args: list[Node], reset: bool) -> None:
            nonlocal explicit
            if reset:
                cols.clear()
            explicit = True
            if not args:
                return
            first = unwrap(args[0])
            items = o.array_items(first)
            alias2 = o.string_value(args[1]) if len(args) > 1 else None
            for it in (items if items is not None else [first]):
                s = self.string(it)
                if s is None:
                    cols.append(mark_node(it))
                    continue
                s = s.strip()
                if s in self.aliases and self.aliases[s] is not None:       # select("u"): every column of the alias
                    cols.extend(f"{self.q(s)}.{self.q(c)}" for c in self.aliases[s].columns.values())
                else:
                    cols.append(self.text(s) + (f" AS {self.q(alias2)}" if alias2 and items is None else ""))

        def join(kind_sql: str, args: list[Node], sel: bool) -> None:
            if not args:
                return
            target = unwrap(args[0])
            a2 = o.string_value(args[1]) if len(args) > 1 else ""
            cond = self.string(args[2]) if len(args) > 2 else None
            s = o.string_value(target)
            if s and "." in s and s.split(".")[0] in self.aliases and self.aliases[s.split(".")[0]] is not None:
                owner_alias, prop = s.split(".", 1)
                owner = self.aliases[owner_alias]
                got = self.join_on(owner, self.q(owner_alias), prop, a2 or prop)
                if got is None:
                    self.lower(1, f"relation {owner.cls}.{prop} could not be read from the entity")
                    self.aliases[a2 or prop] = None
                    joins.append(f" {kind_sql} {mark(s)} AS {self.q(a2 or prop)} ON {mark('relation ' + s)}")
                    return
                self.aliases[a2 or prop] = got[1]
                joins.append(f" {kind_sql} {got[0]}" + (f" AND {self.text(cond)}" if cond else ""))
                if sel:
                    cols.extend(f"{self.q(a2 or prop)}.{self.q(c)}" for c in got[1].columns.values())
                return
            ent2 = self.lib.entity(txt(target), self.f.rel) if target is not None and target.type == "identifier" else None
            if ent2 is not None:
                self.aliases[a2] = ent2
                joins.append(f" {kind_sql} {self.table(ent2)} AS {self.q(a2)} ON {self.text(cond) if cond else 'TRUE'}")
                if sel:
                    cols.extend(f"{self.q(a2)}.{self.q(c)}" for c in ent2.columns.values())
            elif s:
                self.aliases[a2] = None
                joins.append(f" {kind_sql} {o.qname(self.engine, s)} AS {self.q(a2)} ON {self.text(cond) if cond else 'TRUE'}")
            else:
                joins.append(f" {kind_sql} {mark_node(target)} AS {self.q(a2 or 'j')} ON {self.text(cond) if cond else 'TRUE'}")

        for name, args, _c in post:
            if name in ("select", "addSelect"):
                select(args, name == "select")
            elif name in ("leftJoin", "innerJoin", "leftJoinAndSelect", "innerJoinAndSelect", "leftJoinAndMapOne", "leftJoinAndMapMany",
                          "innerJoinAndMapOne", "innerJoinAndMapMany"):
                jargs = args[1:] if "AndMap" in name else args
                join("INNER JOIN" if name.startswith("inner") else "LEFT JOIN", jargs, "AndSelect" in name or "AndMap" in name)
            elif name in ("where", "andWhere"):
                if name == "where":
                    wheres.clear()
                wheres.append(self.cond(args))
            elif name == "orWhere":
                p = self.cond(args)
                if wheres:
                    wheres[-1] = f"({wheres[-1]} OR {p})"
                else:
                    wheres.append(p)
            elif name in ("groupBy", "addGroupBy") and args:
                s = self.string(args[0])
                groups.append(self.text(s) if s else mark_node(args[0]))
            elif name in ("having", "andHaving"):
                havings.append(self.cond(args))
            elif name in ("orderBy", "addOrderBy") and args:
                s = self.string(args[0])
                d = o.string_value(args[1]) if len(args) > 1 else ""
                if len(args) > 1 and d is None:
                    self.notes.append(f"sort direction decided at run time: {mark_node(args[1])}")
                orders.append((self.text(s) if s else mark_node(args[0])) + (" DESC" if (d or "").upper() == "DESC" else ""))
            elif name in ("take", "limit") and args:
                limit = o.value(args[0])
            elif name in ("skip", "offset") and args:
                offset = o.value(args[0])
            elif name == "set" and args:
                obj = as_object(self.f, args[0], self.root)
                if obj is None:
                    sets.append(f"{mark('columns of ' + txt(args[0]))} = {mark_node(args[0])}")
                else:
                    for k, v in obj.entries:
                        body = o.callback_body(v)
                        raw = o.string_value(body) if body is not None else None
                        c = self.q(ent.columns.get(k, k)) if ent else self.q(k)
                        sets.append(f"{c} = {raw if raw is not None else o.value(v)}")
                    sets.extend(f"{mark(e)} = {mark(e)}" for e in obj.extra)
            elif name == "values" and args:
                values = args[0]
            elif name == "withDeleted":
                with_deleted = True
            elif name == "returning" and args:
                s = self.string(args[0])
                returning = " RETURNING " + (s if s else mark_node(args[0]))
            elif name in QB_TERMINAL:
                terminal = name
            elif name in ("update", "delete", "insert", "from", "into", "softDelete", "restore", "setParameter", "setParameters",
                          "setLock", "cache", "printSql", "useTransaction", "distinct", "comment", "setFindOptions", "orIgnore",
                          "onConflict", "orUpdate", "updateEntity", "callListeners", "clone", "then", "catch", "finally", "map"):
                if name in ("setFindOptions", "onConflict", "orUpdate", "orIgnore"):
                    self.lower(1, f"step .{name}() is not translated")
            else:
                self.lower(1, f"step .{name}() is not translated")
        if not terminal:
            self.lower(1, "the builder is not executed in this expression: it is continued or passed on elsewhere")
        if ent is not None and ent.deleted_at and not with_deleted and kind == "select" \
                and ent.columns[ent.deleted_at] not in " ".join(wheres):
            wheres.append(f"{ref}.{self.q(ent.columns[ent.deleted_at])} IS NULL")
        where = (" WHERE " + " AND ".join(f"({w})" if " OR " in w and not w.startswith("(") else w for w in wheres)) if wheres else ""
        if kind == "select":
            if not explicit and ent is not None:
                cols = [f"{ref}.{self.q(c)}" for c in ent.columns.values()] + cols
            if terminal == "getCount":
                cols = ["COUNT(1)"]
            if not cols:
                cols = ["*"]
            sql = (f"SELECT {', '.join(dict.fromkeys(cols))} FROM {tbl} AS {ref}{''.join(joins)}{where}"
                   + (" GROUP BY " + ", ".join(groups) if groups else "") + (" HAVING " + " AND ".join(havings) if havings else "")
                   + (" ORDER BY " + ", ".join(orders) if orders else "")
                   + (f" LIMIT {limit}" if limit else "") + (f" OFFSET {offset}" if offset else ""))
            if terminal == "getManyAndCount":
                self.notes.append("getManyAndCount also runs a COUNT of the same statement")
        elif kind == "update":
            if not sets:
                sets = [f"{mark('columns')} = {mark('values')}"]
            sql = f"UPDATE {tbl} SET {', '.join(sets)}{self._plain(where, ref)}{returning}"
        elif kind == "delete":
            sql = f"DELETE FROM {tbl}{self._plain(where, ref)}{returning}"
        elif kind in ("softDelete", "restore"):
            dcol = self.q(ent.columns[ent.deleted_at]) if ent is not None and ent.deleted_at else mark("delete date column")
            sql = f"UPDATE {tbl} SET {dcol} = {'CURRENT_TIMESTAMP' if kind == 'softDelete' else 'NULL'}{self._plain(where, ref)}"
        else:
            uv = unwrap(values)
            rows = o.array_items(uv)
            first = rows[0] if rows else uv
            obj = as_object(self.f, first, self.root) if first is not None else None
            if obj is None or not obj.entries:
                sql = f"INSERT INTO {tbl} ({mark('columns of ' + txt(uv))}) VALUES ({mark_node(uv)}){returning}"
            else:
                names = [self.q(ent.columns.get(k, k)) if ent else self.q(k) for k, _ in obj.entries]
                sql = f"INSERT INTO {tbl} ({', '.join(names)}) VALUES ({', '.join(o.value(v) for _, v in obj.entries)}){returning}"
        return o.make_site(self.f, top, txt(fn), self.engine, sql, top, library=NAME, table=ent.table if ent else raw_table,
                           operation="queryBuilder." + kind, confidence=o.CONFIDENCE[self.level], notes=self.notes)

    def _plain(self, where: str, ref: str) -> str:
        """UPDATE / DELETE name the table, not the alias."""
        return where.replace(ref + ".", "")
