"""JPA / Hibernate mapping metadata and the translation of JPQL / HQL to SQL over the mapped tables.

Two parts, both free of I/O so they can be tested on text:

* `Model`: entities read from `@Entity`, `@Table`, `@Column`, `@Id`, `@JoinColumn`, the association annotations
  with their join tables, `@Embedded`, `@MappedSuperclass` and single-table inheritance. It answers "which table
  and column is `UserEntity.realmId`" and lists a table definition (columns, primary key, indexes) per entity.
* `translate()`: a JPQL or HQL statement rewritten as plain SQL: entity names become tables, paths `a.b.c` become
  columns and joins, `JOIN FETCH` becomes a join whose columns are selected, constructor expressions become
  their arguments, an entity in the select list becomes its columns. Named parameters stay as `:name`.

What cannot be translated raises `Untranslatable` with the reason; nothing is guessed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .schema import Table


class Untranslatable(Exception):
    """The statement uses something this translator does not know. The message is the counted reason."""


# ------------------------------------------------------------------------------------------------ model
@dataclass
class Attr:
    name: str
    kind: str = "basic"          # basic | id | embedded | embedded_id | to_one | to_many | elements | formula
    column: str = ""             # the column of a basic attribute, the foreign key of an owning to-one
    type: str = ""               # Java type; for associations and embeddables the target class
    relation: str = ""           # ManyToOne | OneToOne | OneToMany | ManyToMany
    mapped_by: str = ""
    join_table: str = ""
    join_columns: list[str] = field(default_factory=list)       # in the join/collection table: back to the owner
    inverse_columns: list[str] = field(default_factory=list)    # in the join table: to the target
    fetch: str = ""              # eager | lazy
    batch_size: int = 0
    overrides: dict[str, str] = field(default_factory=dict)     # embedded attribute -> column
    explicit: bool = False       # the column name is written in the source, not derived by a naming strategy
    unique: bool = False
    line: int = 0
    java_type: str = ""          # declared type as written (List<Foo>)
    key_column: str = ""         # @MapKeyColumn of a map-valued collection
    id_part: bool = False        # @Id on an association: its foreign key is part of the primary key
    snake: bool = False          # names of this attribute go through Spring Boot's naming strategy


@dataclass
class Entity:
    cls: str
    name: str                    # entity name used in JPQL
    kind: str = "entity"         # entity | mapped | embeddable
    table: str = ""
    table_explicit: bool = False
    supers: list[str] = field(default_factory=list)
    attrs: dict[str, Attr] = field(default_factory=dict)
    inheritance: str = ""        # SINGLE_TABLE | JOINED | TABLE_PER_CLASS, on the root of a hierarchy
    indexes: list[dict] = field(default_factory=list)
    file: str = ""
    line: int = 0
    id_class: str = ""
    snake: bool = False          # the entity lives in (or is used by a repository of) a Spring Boot module


_SNAKE_SKIP = re.compile(r"[^A-Za-z0-9_.]")


def spring_snake(name: str) -> str:
    """Spring Boot's physical naming strategy: dots to underscores, camel case to snake case, lower case."""
    name = name.replace(".", "_")
    out = []
    for i, c in enumerate(name):
        if 0 < i < len(name) - 1 and name[i - 1].islower() and c.isupper() and name[i + 1].islower():
            out.append("_")
        out.append(c)
    return "".join(out).lower()


def _clean_name(name: str) -> str:
    return name.strip().strip("`\"[]")


@dataclass
class OrmTable(Table):
    """A table defined by an ORM mapping (JPA entity, Diesel `table!`). `indexes` ([{name, columns, unique}])
    lists the primary key, unique constraints and declared indexes, the shape the TypeScript schemas use."""
    indexes: list[dict] = field(default_factory=list)
    source: str = "jpa"


JpaTable = OrmTable


class Model:
    def __init__(self, snake: bool = False):
        self.snake = snake                      # Spring Boot naming: names pass through `spring_snake`
        self.entities: dict[str, Entity] = {}   # class name -> entity, mapped superclass or embeddable
        self.by_name: dict[str, Entity] = {}    # JPQL entity name -> entity
        self.supers: dict[str, list[str]] = {}  # class -> superclasses, for classes that are not mapped too
        # `pkg.Type.NAME` in a query: "enum" | ("value", text) | None when the type is not in the repository
        self.constant = lambda path: None
        self._attrs: dict[str, dict[str, Attr]] = {}

    # ---- building ---------------------------------------------------------------------------------
    def add(self, e: Entity) -> None:
        if e.cls in self.entities and self.entities[e.cls].kind == "entity" and e.kind != "entity":
            return
        self.entities[e.cls] = e
        if e.kind == "entity":
            self.by_name[e.name] = e
        self._attrs.clear()

    def name(self, written: str, explicit: bool) -> str:
        """A name as written in the mapping. Spring Boot's naming strategy is applied per entity (make_snake)."""
        return _clean_name(written)

    @staticmethod
    def _nm(text: str, snake: bool) -> str:
        return spring_snake(text) if snake else text

    def make_snake(self, e: Entity) -> None:
        """Spring Boot's physical naming strategy for one entity: every name, written or derived, becomes
        snake case. Decided per entity, because one repository can hold Spring Boot and plain JPA modules."""
        if e.snake:
            return
        e.snake = True
        self.snake = True
        if e.table:
            e.table = ".".join(spring_snake(p) for p in e.table.split("."))
        for ix in e.indexes:
            ix["columns"] = [spring_snake(c) for c in ix["columns"]]
        for a in e.attrs.values():
            a.snake = True
            a.column = spring_snake(a.column) if a.column else a.column
            a.join_table = ".".join(spring_snake(p) for p in a.join_table.split(".")) if a.join_table else a.join_table
            a.join_columns = [spring_snake(c) for c in a.join_columns]
            a.inverse_columns = [spring_snake(c) for c in a.inverse_columns]
            a.key_column = spring_snake(a.key_column) if a.key_column else a.key_column
            a.overrides = {k: spring_snake(v) for k, v in a.overrides.items()}
        self._attrs.clear()

    # ---- lookups ----------------------------------------------------------------------------------
    def entity(self, name: str) -> Entity | None:
        name = name.rsplit(".", 1)[-1]
        e = self.by_name.get(name) or self.entities.get(name)
        if e is None:
            low = name.lower()
            hits = [x for n, x in self.by_name.items() if n.lower() == low]
            e = hits[0] if len(hits) == 1 else None
        return e if e is not None and e.kind == "entity" else None

    def chain(self, e: Entity) -> list[Entity]:
        """The entity and its mapped ancestors, nearest first."""
        out, seen, queue = [], set(), [e.cls]
        while queue:
            cls = queue.pop(0)
            if cls in seen:
                continue
            seen.add(cls)
            cur = self.entities.get(cls)
            if cur is not None:
                out.append(cur)
                queue.extend(cur.supers)
            else:
                queue.extend(self.supers.get(cls, ()))
        return out

    def root(self, e: Entity) -> Entity:
        """The entity whose table holds this entity's rows: the top entity of a single-table hierarchy."""
        top = e
        for anc in self.chain(e)[1:]:
            if anc.kind == "entity":
                top = anc
        if top is not e and (top.inheritance or "SINGLE_TABLE") == "SINGLE_TABLE" and not e.table_explicit:
            return top
        return e

    def table(self, e: Entity) -> str:
        r = self.root(e)
        return r.table or self._nm(r.name, r.snake)

    def attrs(self, e: Entity) -> dict[str, Attr]:
        cached = self._attrs.get(e.cls)
        if cached is None:
            cached = {}
            for anc in reversed(self.chain(e)):
                cached.update(anc.attrs)
            self._attrs[e.cls] = cached
        return cached

    def attr(self, e: Entity, name: str) -> Attr | None:
        attrs = self.attrs(e)
        a = attrs.get(name)
        if a is None:
            low = name.lower()
            hits = [x for n, x in attrs.items() if n.lower() == low]
            a = hits[0] if len(hits) == 1 else None
        return a

    def embeddable(self, cls: str) -> Entity | None:
        e = self.entities.get(cls.rsplit(".", 1)[-1])
        return e if e is not None and e.kind in ("embeddable", "mapped", "entity") else None

    def column(self, a: Attr) -> str:
        return a.column or self._nm(a.name, a.snake)

    def embedded_columns(self, a: Attr, overrides: dict[str, str] | None = None, prefix: str = "") -> list[tuple[str, str]]:
        """(attribute path, column) of every column an embedded attribute spans."""
        emb = self.embeddable(a.type)
        if emb is None:
            return []
        over = {**a.overrides, **(overrides or {})}
        out = []
        for sub in self.attrs(emb).values():
            path = prefix + sub.name
            if sub.kind in ("basic", "id"):
                out.append((path, over.get(sub.name) or self.column(sub)))
            elif sub.kind == "to_one" and not sub.mapped_by:
                out.append((path, over.get(sub.name) or self.fk(sub)))
            elif sub.kind in ("embedded", "embedded_id"):
                nested = {k[len(sub.name) + 1:]: v for k, v in over.items() if k.startswith(sub.name + ".")}
                out.extend(self.embedded_columns(sub, nested, path + "."))
        return out

    def pk(self, e: Entity) -> list[str]:
        cols = []
        for a in self.attrs(e).values():
            if a.kind == "id":
                cols.append(self.column(a))
            elif a.kind == "embedded_id":
                cols.extend(c for _, c in self.embedded_columns(a))
            elif a.kind == "to_one" and a.id_part and not a.mapped_by:
                cols.append(self.fk(a))
        return cols

    def pk_attr(self, e: Entity) -> Attr | None:
        ids = [a for a in self.attrs(e).values() if a.kind in ("id", "embedded_id")]
        return ids[0] if len(ids) == 1 else None

    def fk(self, a: Attr) -> str:
        """The foreign-key column of an owning to-one association."""
        if a.column:
            return a.column
        target = self.entities.get(a.type)
        pk = self.pk(target) if target is not None else []
        return self._nm(f"{a.name}_{pk[0] if len(pk) == 1 else 'id'}", a.snake)

    def columns(self, e: Entity) -> list[str]:
        """Every column the entity's own table row has, in declaration order."""
        out: list[str] = []
        for a in self.attrs(e).values():
            if a.kind in ("basic", "id"):
                out.append(self.column(a))
            elif a.kind in ("embedded", "embedded_id"):
                out.extend(c for _, c in self.embedded_columns(a))
            elif a.kind == "to_one" and not a.mapped_by:
                out.append(self.fk(a))
        seen: set[str] = set()
        return [c for c in out if not (c in seen or seen.add(c))]

    def inverse(self, owner: Entity, a: Attr) -> tuple[Entity, Attr] | None:
        """For `mappedBy`: the attribute on the other side that owns the association."""
        target = self.entities.get(a.type)
        if target is None or not a.mapped_by:
            return None
        other = self.attr(target, a.mapped_by.split(".")[-1])
        return (target, other) if other is not None else None

    def collection_table(self, owner: Entity, a: Attr) -> tuple[str, str, str]:
        """(table, column back to the owner, column to the target) of a join or collection table."""
        if a.mapped_by:
            inv = self.inverse(owner, a)
            if inv is None:
                raise Untranslatable("mappedBy names an attribute that was not found")
            target, other = inv
            table, back, to = self.collection_table(target, other)
            return table, to, back
        target = self.entities.get(a.type)
        table = a.join_table or self._nm(f"{self.table(owner)}_{self.table(target) if target is not None else a.name}", a.snake)
        opk = self.pk(owner)
        back = a.join_columns[0] if a.join_columns else self._nm(f"{owner.name}_{opk[0] if len(opk) == 1 else 'id'}", a.snake)
        if a.kind == "elements":
            return table, back, a.column or self._nm(a.name, a.snake)
        tpk = self.pk(target) if target is not None else []
        to = a.inverse_columns[0] if a.inverse_columns else self._nm(f"{a.name}_{tpk[0] if len(tpk) == 1 else 'id'}", a.snake)
        return table, back, to

    # ---- table definitions ------------------------------------------------------------------------
    def tables(self) -> list[JpaTable]:
        out: dict[str, JpaTable] = {}
        for e in self.entities.values():
            if e.kind != "entity":
                continue
            name = self.table(e)
            if not re.fullmatch(r"[A-Za-z_][\w.$]*", name or ""):
                continue
            cols = []
            attrs = self.attrs(e)
            for a in attrs.values():
                if a.kind in ("basic", "id"):
                    cols.append({"name": self.column(a), "type": a.type})
                elif a.kind in ("embedded", "embedded_id"):
                    cols.extend({"name": c, "type": ""} for _, c in self.embedded_columns(a))
                elif a.kind == "to_one" and not a.mapped_by:
                    cols.append({"name": self.fk(a), "type": a.type})
            pk = self.pk(e)
            indexes = [{"name": "", "columns": pk, "unique": True, "primary": True}] if pk else []
            for anc in self.chain(e):
                indexes.extend(anc.indexes)
            indexes.extend({"name": "", "columns": [self.column(a)], "unique": True} for a in attrs.values()
                           if a.unique and a.kind == "basic")
            t = out.get(name)
            if t is None:
                out[name] = JpaTable(name=name, columns=cols, defined_at=[f"{e.file}:{e.line}"], primary_key=", ".join(pk),
                                     indexes=indexes)
            else:                     # a single-table hierarchy: the subclasses add their columns
                have = {c["name"] for c in t.columns}
                t.columns.extend(c for c in cols if c["name"] not in have)
                t.defined_at.append(f"{e.file}:{e.line}")
            # join and collection tables this entity owns
            for a in attrs.values():
                if a.kind in ("to_many", "elements") and not a.mapped_by and (a.join_table or a.kind == "elements" or a.relation == "ManyToMany"):
                    try:
                        jt, back, to = self.collection_table(e, a)
                    except Untranslatable:
                        continue
                    if jt and jt not in out and re.fullmatch(r"[A-Za-z_][\w.$]*", jt):
                        out[jt] = JpaTable(name=jt, columns=[{"name": back, "type": ""}, {"name": to, "type": ""}],
                                           defined_at=[f"{e.file}:{a.line or e.line}"], indexes=[])
        return list(out.values())


# ------------------------------------------------------------------------------------------ JPQL tokens
_TOKEN = re.compile(r"""
    (?P<ws>\s+|--[^\n]*|/\*.*?\*/)
  | (?P<ph>«[^»]*»)
  | (?P<str>'(?:[^']|'')*')
  | (?P<spel>[:?]?\#\{(?:[^{}]|\{[^{}]*\})*\})
  | (?P<param>:[A-Za-z_][\w.]*|\?\d*)
  | (?P<num>\d+(?:\.\d+)?(?:[eE][+-]?\d+)?[LlDdFf]?)
  | (?P<id>[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*(?:\.\*)?)
  | (?P<op><>|!=|\^=|<=|>=|\|\||::|[=<>+\-*/%(),;\[\].])
""", re.X | re.S)


@dataclass
class Tok:
    kind: str                    # id | str | num | param | ph | op | grp | spel
    text: str = ""
    items: list["Tok"] = field(default_factory=list)

    @property
    def up(self) -> str:
        return self.text.upper() if self.kind == "id" else ""


def tokenize(text: str) -> list[Tok]:
    stack: list[list[Tok]] = [[]]
    pos = 0
    while pos < len(text):
        m = _TOKEN.match(text, pos)
        if m is None:
            raise Untranslatable("character the JPQL reader does not know")
        pos = m.end()
        kind = m.lastgroup
        if kind == "ws":
            continue
        t = m.group(0)
        if kind == "op" and t == "(":
            stack.append([])
        elif kind == "op" and t == ")":
            if len(stack) == 1:
                raise Untranslatable("unbalanced parentheses")
            items = stack.pop()
            stack[-1].append(Tok("grp", "", items))
        else:
            stack[-1].append(Tok(kind, t))
    if len(stack) != 1:
        raise Untranslatable("unbalanced parentheses")
    return stack[0]


KEYWORDS = {
    "SELECT", "FROM", "WHERE", "GROUP", "BY", "HAVING", "ORDER", "AND", "OR", "NOT", "IN", "LIKE", "ILIKE", "IS", "NULL",
    "BETWEEN", "CASE", "WHEN", "THEN", "ELSE", "END", "AS", "DISTINCT", "ASC", "DESC", "NULLS", "FIRST", "LAST", "EXISTS",
    "ALL", "ANY", "SOME", "TRUE", "FALSE", "EMPTY", "MEMBER", "OF", "ESCAPE", "JOIN", "LEFT", "RIGHT", "INNER", "OUTER",
    "FULL", "CROSS", "FETCH", "ON", "WITH", "SET", "UPDATE", "DELETE", "INSERT", "INTO", "VALUES", "UNION", "INTERSECT",
    "EXCEPT", "LIMIT", "OFFSET", "ROWS", "ROW", "ONLY", "NEXT", "BOTH", "LEADING", "TRAILING", "CURRENT_DATE",
    "CURRENT_TIME", "CURRENT_TIMESTAMP", "LOCAL", "DATE", "TIME", "DATETIME", "OVER", "PARTITION", "FILTER", "WITHIN",
    "YEAR", "MONTH", "DAY", "HOUR", "MINUTE", "SECOND", "WEEK", "QUARTER", "EPOCH", "INTERVAL", "COLLATE", "NEW",
    "OBJECT", "TIES", "PERCENT", "RECURSIVE", "LATERAL", "UNBOUNDED", "PRECEDING", "FOLLOWING", "CURRENT", "RANGE",
}
CLAUSE_WORDS = ("SELECT", "FROM", "WHERE", "GROUP", "HAVING", "ORDER", "LIMIT", "OFFSET", "SET", "FETCH", "VALUES")
JOIN_WORDS = ("JOIN", "LEFT", "RIGHT", "INNER", "FULL", "CROSS")
SET_OPS = ("UNION", "INTERSECT", "EXCEPT")
CAST_TYPES = {"STRING": "VARCHAR", "INTEGER": "INTEGER", "INT": "INTEGER", "LONG": "BIGINT", "SHORT": "SMALLINT",
              "DOUBLE": "DOUBLE PRECISION", "FLOAT": "REAL", "BIGDECIMAL": "DECIMAL", "BIGINTEGER": "NUMERIC",
              "BOOLEAN": "BOOLEAN", "CHARACTER": "CHAR", "LOCALDATE": "DATE", "LOCALDATETIME": "TIMESTAMP",
              "INSTANT": "TIMESTAMP", "UUID": "UUID", "BYTE": "SMALLINT", "TEXT": "TEXT"}
UNSUPPORTED_FUNCS = {"KEY", "VALUE", "ENTRY", "INDEX", "TREAT", "ELEMENTS", "INDICES", "MAXELEMENT", "MINELEMENT",
                     "MAXINDEX", "MININDEX", "TYPE"}
ENUM_PATH = re.compile(r"^(?:[\w$]+\.)*[A-Z][\w$]*\.[A-Z][A-Z0-9_]*$")


@dataclass
class Bind:
    kind: str                    # entity | embed | elem | subq
    q: str                       # SQL qualifier (alias, or the table name in UPDATE and DELETE)
    entity: Entity | None = None
    overrides: dict[str, str] = field(default_factory=dict)
    value_col: str = ""
    owner: Entity | None = None
    key_col: str = ""


@dataclass
class Coll:
    """A path that ends in a collection: usable only in IS EMPTY, SIZE() and MEMBER OF."""
    bind: Bind
    attr: Attr


class Env:
    def __init__(self, parent: "Env | None" = None):
        self.parent = parent
        self.binds: dict[str, Bind] = {}
        self.order: list[str] = []

    def add(self, alias: str, b: Bind) -> None:
        self.binds[alias.lower()] = b
        self.order.append(alias.lower())

    def get(self, alias: str) -> Bind | None:
        env: Env | None = self
        while env is not None:
            b = env.binds.get(alias.lower())
            if b is not None:
                return b
            env = env.parent
        return None

    def default(self) -> Bind | None:
        roots = [b for b in self.binds.values() if b.kind == "entity"]
        return roots[0] if len(roots) >= 1 and (len(roots) == 1 or "" in self.binds) else None

    def taken(self, alias: str) -> bool:
        return self.get(alias) is not None


@dataclass
class Result:
    sql: str
    notes: list[str] = field(default_factory=list)
    selected: list[Entity] = field(default_factory=list)      # entities returned whole by the outermost SELECT
    fetched: list[tuple[str, str]] = field(default_factory=list)   # (entity class, attribute) joined with FETCH
    kind: str = "select"
    root: Entity | None = None
    assumed: bool = False        # a table or column name came from the naming strategy, not from the source


class _Block:
    """One SELECT / UPDATE / DELETE being translated: its FROM pieces and the implicit joins found on the way."""

    def __init__(self, env: Env, mutating: bool = False):
        self.env = env
        self.pieces: list[str] = []
        self.sink: list[str] = self.pieces
        self.implicit: dict[tuple[str, str], Bind] = {}
        self.mutating = mutating
        self.n = 0


class Translator:
    def __init__(self, model: Model):
        self.m = model
        self.notes: list[str] = []
        self.selected: list[Entity] = []
        self.fetched: list[tuple[str, str]] = []
        self.assumed = False
        self.depth = 0
        self._aliases = 0
        self.no_expand = False

    def note(self, text: str) -> None:
        if text not in self.notes:
            self.notes.append(text)

    # ---- names ------------------------------------------------------------------------------------
    def _col(self, a: Attr) -> str:
        if not a.explicit:
            self.assumed = True
        return self.m.column(a)

    def _table(self, e: Entity) -> str:
        r = self.m.root(e)
        if not r.table_explicit:
            self.assumed = True
        if r is not e:
            self.note(f"{e.name} is stored in the table of {r.name} (single-table inheritance); the discriminator predicate is not shown")
        elif r.inheritance == "JOINED":
            self.note(f"{e.name} uses JOINED inheritance; columns of the other tables in the hierarchy are not joined")
        return self.m.table(e)

    def _pk(self, e: Entity) -> list[str]:
        pk = self.m.pk(e)
        if not pk:
            raise Untranslatable("entity without a mapped @Id")
        return pk

    def _fresh(self, block: _Block, base: str) -> str:
        base = re.sub(r"\W", "_", base)[:20].lower() or "j"
        while True:
            self._aliases += 1
            alias = f"{base}_{self._aliases}"
            if not block.env.taken(alias):
                return alias

    # ---- statements -------------------------------------------------------------------------------
    def statement(self, items: list[Tok], env: Env | None = None) -> str:
        while items and items[-1].kind == "op" and items[-1].text == ";":
            items = items[:-1]
        # ( query ) at the top
        while len(items) == 1 and items[0].kind == "grp":
            items = items[0].items
        if not items:
            raise Untranslatable("empty statement")
        parts, ops, cur = [], [], []
        i = 0
        while i < len(items):
            t = items[i]
            if t.up in SET_OPS:
                parts.append(cur)
                op = t.up
                if i + 1 < len(items) and items[i + 1].up in ("ALL", "DISTINCT"):
                    op += " " + items[i + 1].up
                    i += 1
                ops.append(op)
                cur = []
            else:
                cur.append(t)
            i += 1
        parts.append(cur)
        if len(parts) > 1:
            out = [self.statement(parts[0], env)]
            for op, p in zip(ops, parts[1:]):
                out.append(op)
                out.append(self.statement(p, env))
            return " ".join(out)
        head = items[0].up
        if head in ("SELECT", "FROM"):
            return self._select(items, env)
        if head == "UPDATE":
            return self._update(items, env)
        if head == "DELETE":
            return self._delete(items, env)
        if head == "INSERT":
            return self._insert(items, env)
        if head == "WITH":
            raise Untranslatable("WITH (common table expression) in HQL")
        raise Untranslatable("not a SELECT, UPDATE, DELETE or INSERT")

    @staticmethod
    def _clauses(items: list[Tok], words: tuple[str, ...] = CLAUSE_WORDS) -> list[tuple[str, list[Tok]]]:
        out: list[tuple[str, list[Tok]]] = []
        name, cur = "", []
        i = 0
        while i < len(items):
            t = items[i]
            up = t.up
            nxt = items[i + 1] if i + 1 < len(items) else None
            is_clause = up in words and "." not in t.text
            if is_clause and up in ("GROUP", "ORDER") and not (nxt is not None and nxt.up == "BY"):
                is_clause = False
            if is_clause and up == "FETCH" and not (nxt is not None and nxt.up in ("FIRST", "NEXT")):
                is_clause = False
            if is_clause and up in ("LIMIT", "OFFSET", "VALUES", "SET") and nxt is None:
                is_clause = False
            if is_clause and up == "FROM" and name == "DELETE" and not cur:
                is_clause = False
            if is_clause and up == "SELECT" and name == "INSERT":
                is_clause = True
            if is_clause:
                if name or cur:
                    out.append((name, cur))
                name, cur = up, []
                if up in ("GROUP", "ORDER"):
                    i += 1
            else:
                cur.append(t)
            i += 1
        out.append((name, cur))
        return out

    def _select(self, items: list[Tok], parent: Env | None) -> str:
        top = self.depth == 0 and parent is None
        self.depth += 1
        try:
            clauses = self._clauses(items)
            get = {n: c for n, c in clauses}
            if "FROM" not in get:
                raise Untranslatable("SELECT without FROM")
            env = Env(parent)
            block = _Block(env)
            fetch_binds = self._from(get["FROM"], block)
            sel_items = get.get("SELECT")
            if sel_items is None:
                first = env.binds[env.order[0]]
                select = self._entity_columns(first, top)
            else:
                select = self._select_list(sel_items, block, top)
            for b in fetch_binds:
                if b.entity is not None and sel_items is not None and "COUNT" not in {t.up for t in sel_items}:
                    select += ", " + ", ".join(f"{b.q}.{c}" for c in self.m.columns(b.entity))
            tail = []
            for name, toks in clauses:
                if name in ("SELECT", "FROM", ""):
                    continue
                kw = {"GROUP": "GROUP BY", "ORDER": "ORDER BY"}.get(name, name)
                tail.append(kw + " " + self._expr(toks, block))
            return "SELECT " + select + " FROM " + " ".join(block.pieces) + (" " + " ".join(tail) if tail else "")
        finally:
            self.depth -= 1

    def _update(self, items: list[Tok], parent: Env | None) -> str:
        clauses = self._clauses(items[1:], ("SET", "WHERE"))
        head = clauses[0][1]
        if not head or head[0].kind != "id":
            raise Untranslatable("UPDATE without an entity name")
        if head[0].up == "VERSIONED":
            head = head[1:]
        e = self.m.entity(head[0].text)
        if e is None:
            raise Untranslatable("entity not found: mapping not in the repository")
        table = self._table(e)
        env = Env(parent)
        block = _Block(env, mutating=True)
        alias = next((t.text for t in head[1:] if t.kind == "id" and t.up != "AS"), "")
        bind = Bind("entity", table, e)
        env.add(alias, bind)
        if alias:
            env.add("", bind)
        sets, where = [], ""
        for name, toks in clauses[1:]:
            if name == "SET":
                for part in _split(toks, ","):
                    eq = next((k for k, t in enumerate(part) if t.kind == "op" and t.text == "="), -1)
                    if eq < 1:
                        raise Untranslatable("SET item without '='")
                    target = self._expr(part[:eq], block)
                    sets.append(target.rsplit(".", 1)[-1] + " = " + self._expr(part[eq + 1:], block))
            elif name == "WHERE":
                where = " WHERE " + self._expr(toks, block)
        if not sets:
            raise Untranslatable("UPDATE without SET")
        if block.pieces:
            raise Untranslatable("path through an association in UPDATE or DELETE")
        self.root_entity = e
        return f"UPDATE {table} SET " + ", ".join(sets) + where

    def _delete(self, items: list[Tok], parent: Env | None) -> str:
        rest = items[1:]
        if rest and rest[0].up == "FROM":
            rest = rest[1:]
        clauses = self._clauses(rest, ("WHERE",))
        head = clauses[0][1]
        if not head or head[0].kind != "id":
            raise Untranslatable("DELETE without an entity name")
        e = self.m.entity(head[0].text)
        if e is None:
            raise Untranslatable("entity not found: mapping not in the repository")
        table = self._table(e)
        env = Env(parent)
        block = _Block(env, mutating=True)
        alias = next((t.text for t in head[1:] if t.kind == "id" and t.up != "AS"), "")
        bind = Bind("entity", table, e)
        env.add(alias, bind)
        if alias:
            env.add("", bind)
        where = ""
        for name, toks in clauses[1:]:
            if name == "WHERE":
                where = " WHERE " + self._expr(toks, block)
        if block.pieces:
            raise Untranslatable("path through an association in UPDATE or DELETE")
        self.root_entity = e
        return f"DELETE FROM {table}" + where

    def _insert(self, items: list[Tok], parent: Env | None) -> str:
        rest = items[1:]
        if rest and rest[0].up == "INTO":
            rest = rest[1:]
        if len(rest) < 2 or rest[0].kind != "id":
            raise Untranslatable("INSERT without an entity name")
        e = self.m.entity(rest[0].text)
        if e is None:
            raise Untranslatable("entity not found: mapping not in the repository")
        table = self._table(e)
        cols = ""
        k = 1
        if rest[k].kind == "grp":
            env = Env(parent)
            block = _Block(env, mutating=True)
            env.add("", Bind("entity", table, e))
            cols = " (" + ", ".join(self._expr(p, block).rsplit(".", 1)[-1] for p in _split(rest[k].items, ",")) + ")"
            k += 1
        body = rest[k:]
        if not body:
            raise Untranslatable("INSERT without a source")
        self.root_entity = e
        if body[0].up == "VALUES":
            env = Env(parent)
            env.add("", Bind("entity", table, e))
            tail = self._expr(body[1:], _Block(env, mutating=True))
            return f"INSERT INTO {table}{cols} VALUES " + re.sub(r"(?<![\w.])" + re.escape(table) + r"\.", "", tail)
        self.no_expand = True
        return f"INSERT INTO {table}{cols} " + self.statement(body, parent)

    # ---- FROM -------------------------------------------------------------------------------------
    def _from(self, toks: list[Tok], block: _Block) -> list[Bind]:
        env = block.env
        fetched: list[Bind] = []
        i, n = 0, len(toks)
        first = True

        def alias_at(k: int) -> tuple[str, int]:
            if k < n and toks[k].up == "AS":
                k += 1
            if k < n and toks[k].kind == "id" and "." not in toks[k].text and toks[k].up not in JOIN_WORDS + ("ON", "WITH", "FETCH", "WHERE"):
                return toks[k].text, k + 1
            return "", k

        while i < n:
            t = toks[i]
            if t.kind == "op" and t.text == ",":
                i += 1
                continue
            join_kw = ""
            if t.up in JOIN_WORDS and not (i + 1 < n and toks[i + 1].kind == "grp" and t.up in ("LEFT", "RIGHT")):
                words = []
                while i < n and toks[i].up in JOIN_WORDS + ("OUTER",):
                    words.append(toks[i].up)
                    i += 1
                if "JOIN" not in words:
                    raise Untranslatable("join keyword without JOIN")
                join_kw = " ".join(words)
                fetch = False
                if i < n and toks[i].up == "FETCH":
                    fetch = True
                    i += 1
                if i >= n:
                    raise Untranslatable("JOIN without a target")
                target = toks[i]
                i += 1
                alias, i = alias_at(i)
                cond: list[Tok] = []
                if i < n and toks[i].up in ("ON", "WITH"):
                    i += 1
                    while i < n and not (toks[i].kind == "op" and toks[i].text == ",") and not (
                            toks[i].up in JOIN_WORDS and not (i + 1 < n and toks[i + 1].kind == "grp")):
                        cond.append(toks[i])
                        i += 1
                b = self._join(block, join_kw, target, alias, cond)
                if fetch and b is not None:
                    fetched.append(b)
                continue
            if t.up == "IN" and i + 1 < n and toks[i + 1].kind == "grp":       # FROM Order o, IN (o.items) i
                inner = toks[i + 1].items
                if len(inner) != 1 or inner[0].kind != "id":
                    raise Untranslatable("IN (collection) in FROM with something other than a path")
                alias, i = alias_at(i + 2)
                self._join(block, "JOIN", inner[0], alias, [])
                continue
            # a root: an entity or a subquery
            if t.kind == "grp":
                alias, i = alias_at(i + 1)
                sub = self.statement(t.items, env)
                alias = alias or self._fresh(block, "sub")
                env.add(alias, Bind("subq", alias))
                block.pieces.append(("" if first else "CROSS JOIN ") + f"({sub}) {alias}")
            elif t.kind == "id":
                e = self.m.entity(t.text)
                if e is None:
                    raise Untranslatable("entity not found: mapping not in the repository")
                alias, i = alias_at(i + 1)
                table = self._table(e)
                q = alias or self._fresh(block, e.name[:1])
                b = Bind("entity", q, e)
                env.add(alias, b)
                if not alias:
                    env.add(q, b)
                block.pieces.append(("" if first else "CROSS JOIN ") + f"{table} {q}")
            elif t.kind == "ph":
                raise Untranslatable("entity name decided at run time")
            else:
                raise Untranslatable("FROM item that is not an entity")
            first = False
        if first:
            raise Untranslatable("FROM without an entity")
        return fetched

    def _join(self, block: _Block, kw: str, target: Tok, alias: str, cond: list[Tok]) -> Bind | None:
        env = block.env
        if target.kind == "grp":
            sub = self.statement(target.items, env)
            alias = alias or self._fresh(block, "sub")
            env.add(alias, Bind("subq", alias))
            on = self._on(block, cond)
            block.pieces.append(f"{kw} ({sub}) {alias}" + (f" ON {on}" if on else " ON 1 = 1"))
            return None
        if target.kind != "id":
            raise Untranslatable("JOIN target that is not a path or an entity")
        comps = target.text.split(".")
        head = env.get(comps[0]) if len(comps) > 1 else None
        if head is None:
            e = self.m.entity(target.text)
            if e is None:
                if len(comps) > 1:
                    raise Untranslatable("join path starts at an unknown alias")
                raise Untranslatable("entity not found: mapping not in the repository")
            q = alias or self._fresh(block, e.name[:1])
            b = Bind("entity", q, e)
            table = self._table(e)
            env.add(alias or q, b)
            on = self._on(block, cond)
            block.pieces.append(f"{kw} {table} {q} ON {on}" if on else f"CROSS JOIN {table} {q}")
            return b
        cur = head
        for comp in comps[1:-1]:
            nxt = self._step(block, cur, comp, False)
            if not isinstance(nxt, Bind):
                raise Untranslatable("join path through a column or a collection")
            cur = nxt
        b = self._assoc_join(block, cur, comps[-1], kw, alias)
        if cond:
            on = self._on(block, cond)
            block.pieces[-1] += f" AND ({on})"
        return b

    def _on(self, block: _Block, cond: list[Tok]) -> str:
        if not cond:
            return ""
        saved, tmp = block.sink, []
        block.sink = tmp
        try:
            text = self._expr(cond, block)
        finally:
            block.sink = saved
        block.pieces.extend(tmp)
        return text

    def _assoc_join(self, block: _Block, cur: Bind, name: str, kw: str, alias: str, implicit: bool = False) -> Bind:
        """Join the association `name` of `cur`. Appends the JOIN text and returns the new binding."""
        owner = cur.entity
        if owner is None:
            raise Untranslatable("join from something that is not an entity")
        a = self.m.attr(owner, name)
        if a is None:
            raise Untranslatable("attribute not found on the entity")
        sink = block.sink if implicit else block.pieces
        q = alias or self._fresh(block, name)
        if a.kind in ("embedded", "embedded_id"):
            emb = self.m.embeddable(a.type)
            if emb is None:
                raise Untranslatable("embeddable class not found")
            b = Bind("embed", cur.q, emb, {**a.overrides, **{k[len(name) + 1:]: v for k, v in cur.overrides.items() if k.startswith(name + ".")}})
            block.env.add(alias or q, b)
            return b
        if a.kind == "to_one":
            target = self.m.entities.get(a.type)
            if target is None or target.kind != "entity":
                raise Untranslatable("association target is not a mapped entity in the repository")
            tpk = self._pk(target)
            if len(tpk) != 1:
                raise Untranslatable("join over a composite key")
            table = self._table(target)
            if a.mapped_by:
                inv = self.m.inverse(owner, a)
                if inv is None:
                    raise Untranslatable("mappedBy names an attribute that was not found")
                opk = self._pk(owner)
                on = f"{q}.{self._fk(inv[1], cur)} = {cur.q}.{opk[0]}"
            else:
                on = f"{q}.{tpk[0]} = {cur.q}.{self._fk(a, cur)}"
            sink.append(f"{kw} {table} {q} ON {on}")
            b = Bind("entity", q, target)
            block.env.add(alias or q, b)
            return b
        if a.kind == "to_many":
            target = self.m.entities.get(a.type)
            if target is None or target.kind != "entity":
                raise Untranslatable("association target is not a mapped entity in the repository")
            opk = self._pk(owner)
            if len(opk) != 1:
                raise Untranslatable("join over a composite key")
            table = self._table(target)
            inv = self.m.inverse(owner, a) if a.mapped_by else None
            if inv is not None and inv[1].kind == "to_one":
                sink.append(f"{kw} {table} {q} ON {q}.{self._fk(inv[1], None)} = {cur.q}.{opk[0]}")
            elif a.relation == "OneToMany" and not a.mapped_by and not a.join_table and a.join_columns:
                sink.append(f"{kw} {table} {q} ON {q}.{a.join_columns[0]} = {cur.q}.{opk[0]}")
            else:
                jt, back, to = self.m.collection_table(owner, a)
                if not (a.join_table or (inv is not None and inv[1].join_table)):
                    self.assumed = True
                tpk = self._pk(target)
                if len(tpk) != 1:
                    raise Untranslatable("join over a composite key")
                jq = self._fresh(block, name + "_jt")
                sink.append(f"{kw} {jt} {jq} ON {jq}.{back} = {cur.q}.{opk[0]}")
                sink.append(f"{kw} {table} {q} ON {q}.{tpk[0]} = {jq}.{to}")
            b = Bind("entity", q, target)
            block.env.add(alias or q, b)
            return b
        if a.kind == "elements":
            opk = self._pk(owner)
            if len(opk) != 1:
                raise Untranslatable("join over a composite key")
            jt, back, value = self.m.collection_table(owner, a)
            if not a.join_table:
                self.assumed = True
            sink.append(f"{kw} {jt} {q} ON {q}.{back} = {cur.q}.{opk[0]}")
            emb = self.m.embeddable(a.type)
            b = Bind("embed", q, emb) if emb is not None and emb.kind == "embeddable" else Bind("elem", q, None, value_col=value, key_col=a.key_column)
            block.env.add(alias or q, b)
            return b
        raise Untranslatable("join over a plain column")

    def _fk(self, a: Attr, cur: Bind | None) -> str:
        if not a.column:
            self.assumed = True
        if cur is not None and a.name in cur.overrides:
            return cur.overrides[a.name]
        return self.m.fk(a)

    # ---- paths ------------------------------------------------------------------------------------
    def _step(self, block: _Block, cur: Bind, name: str, last: bool, nxt: str = "", nxt_last: bool = False):
        """One component of a path. Returns a column text, a Bind to continue from, or a Coll."""
        if cur.kind == "subq":
            return f"{cur.q}.{name}"
        if cur.kind == "elem":
            raise Untranslatable("path into a collection of values")
        owner = cur.entity
        a = self.m.attr(owner, name) if owner is not None else None
        if a is None and name == "id" and owner is not None and cur.kind == "entity":
            a = self.m.pk_attr(owner)             # HQL: `.id` is the identifier whatever the attribute is called
        if a is None:
            raise Untranslatable("attribute not found on the entity")
        if a.kind in ("basic", "id"):
            if not last:
                raise Untranslatable("path continues past a plain column")
            if name in cur.overrides:
                return f"{cur.q}.{cur.overrides[name]}"
            return f"{cur.q}.{self._col(a)}"
        if a.kind == "formula":
            raise Untranslatable("@Formula attribute")
        if a.kind in ("embedded", "embedded_id"):
            emb = self.m.embeddable(a.type)
            if emb is None:
                raise Untranslatable("embeddable class not found")
            over = {**a.overrides, **{k[len(name) + 1:]: v for k, v in cur.overrides.items() if k.startswith(name + ".")}}
            if last:
                cols = [c for _, c in self.m.embedded_columns(a, over)]
                if not cols:
                    raise Untranslatable("embeddable without columns")
                return f"{cur.q}.{cols[0]}" if len(cols) == 1 else "(" + ", ".join(f"{cur.q}.{c}" for c in cols) + ")"
            return Bind("embed", cur.q, emb, over)
        if a.kind == "to_one":
            target = self.m.entities.get(a.type)
            if not a.mapped_by:
                if last:
                    return f"{cur.q}.{self._fk(a, cur)}"
                tid = self.m.pk_attr(target) if target is not None else None
                if nxt_last and tid is not None and tid.kind == "id" and (
                        nxt.lower() == tid.name.lower() or (nxt == "id" and self.m.attr(target, "id") is None)):
                    return ("fk", f"{cur.q}.{self._fk(a, cur)}")      # a.user.id is the foreign key itself
            key = (cur.q, name)
            b = block.implicit.get(key)
            if b is None:
                if block.mutating:
                    raise Untranslatable("path through an association in UPDATE or DELETE")
                b = self._assoc_join(block, cur, name, "JOIN", "", implicit=True)
                block.implicit[key] = b
                self.note("a path through an association is written as an inner join")
            if last:
                return f"{b.q}.{self._pk(b.entity)[0]}"
            return b
        if a.kind in ("to_many", "elements"):
            if last:
                return Coll(cur, a)
            raise Untranslatable("path through a collection without a join")
        raise Untranslatable("attribute kind not handled")

    def _path(self, block: _Block, bind: Bind, comps: list[str]):
        cur = bind
        i = 0
        while i < len(comps):
            last = i == len(comps) - 1
            r = self._step(block, cur, comps[i], last, comps[i + 1] if not last else "", i + 1 == len(comps) - 1)
            if isinstance(r, tuple):
                return r[1]
            if isinstance(r, Bind):
                cur = r
                i += 1
                continue
            return r
        return cur

    def _entity_columns(self, b: Bind, top: bool) -> str:
        if b.kind == "elem":
            return f"{b.q}.{b.value_col}"
        if b.kind == "subq":
            return f"{b.q}.*"
        e = b.entity
        if b.kind == "entity" and (not top or self.no_expand):
            pk = self._pk(e)             # an entity in a subquery or an INSERT ... SELECT stands for its key
            return ", ".join(f"{b.q}.{c}" for c in pk)
        if b.kind == "embed":
            cols = [b.overrides.get(a.name) or self._col(a) for a in self.m.attrs(e).values() if a.kind in ("basic", "id")]
        else:
            cols = self.m.columns(e)
            if any(not a.explicit for a in self.m.attrs(e).values() if a.kind in ("basic", "id", "to_one") and not a.mapped_by):
                self.assumed = True
            if top:
                self.selected.append(e)
        if not cols:
            raise Untranslatable("entity without mapped columns")
        return ", ".join(f"{b.q}.{c}" for c in cols)

    def _select_list(self, toks: list[Tok], block: _Block, top: bool) -> str:
        out = []
        lead = ""
        if toks and toks[0].up in ("DISTINCT", "ALL"):
            lead = toks[0].up + " "
            toks = toks[1:]
        for item in _split(toks, ","):
            if not item:
                continue
            core = item
            if len(core) == 1 and core[0].kind == "grp" and len(core[0].items) == 1 and core[0].items[0].kind == "id":
                core = core[0].items
            if len(core) >= 2 and core[0].up == "OBJECT" and core[1].kind == "grp":
                core = core[1].items
            if core and core[0].up == "NEW" and len(core) >= 3 and core[2].kind == "grp":
                out.append(self._select_list(core[2].items, block, top))
                continue
            alias_only = len(core) == 1 or (len(core) == 3 and core[1].up == "AS") or (len(core) == 2 and core[1].kind == "id")
            if alias_only and core[0].kind == "id" and "." not in core[0].text:
                b = block.env.get(core[0].text)
                if b is not None:
                    out.append(self._entity_columns(b, top))
                    continue
            if alias_only and top and not self.no_expand and core[0].kind == "id" and "." in core[0].text:
                # a path that ends in an association selects the associated entity
                comps = core[0].text.split(".")
                b = block.env.get(comps[0])
                if b is not None and b.kind in ("entity", "embed"):
                    r = self._bind_of_path(block, b, comps[1:])
                    if r is not None:
                        out.append(self._entity_columns(r, top))
                        continue
            out.append(self._expr(item, block))
        if not out:
            raise Untranslatable("empty select list")
        return lead + ", ".join(out)

    def _bind_of_path(self, block: _Block, b: Bind, comps: list[str]) -> Bind | None:
        cur = b
        for k, comp in enumerate(comps):
            a = self.m.attr(cur.entity, comp) if cur.entity is not None else None
            if a is None:
                return None
            last = k == len(comps) - 1
            if a.kind == "to_one" and last:
                key = (cur.q, comp)
                nb = block.implicit.get(key)
                if nb is None:
                    nb = self._assoc_join(block, cur, comp, "JOIN", "", implicit=True)
                    block.implicit[key] = nb
                return nb
            if a.kind in ("to_one", "embedded", "embedded_id") and not last:
                r = self._step(block, cur, comp, False)
                if not isinstance(r, Bind):
                    return None
                cur = r
                continue
            return None
        return None

    # ---- expressions ------------------------------------------------------------------------------
    def _is_query(self, items: list[Tok]) -> bool:
        while len(items) == 1 and items[0].kind == "grp":
            items = items[0].items
        return bool(items) and items[0].up in ("SELECT", "FROM") and any(t.up == "FROM" for t in items)

    def _coll_subquery(self, block: _Block, c: Coll, select: str, extra: str = "") -> str:
        owner, a = c.bind.entity, c.attr
        opk = self._pk(owner)
        if len(opk) != 1:
            raise Untranslatable("collection of an entity with a composite key")
        inv = self.m.inverse(owner, a) if a.mapped_by else None
        target = self.m.entities.get(a.type)
        if a.kind == "to_many" and inv is not None and inv[1].kind == "to_one" and target is not None:
            t = self._table(target)
            sel = f"{t}.{self._pk(target)[0]}" if select == "id" else select
            return f"(SELECT {sel} FROM {t} WHERE {t}.{self._fk(inv[1], None)} = {c.bind.q}.{opk[0]}{extra})"
        if a.kind == "to_many" and a.relation == "OneToMany" and not a.mapped_by and not a.join_table and a.join_columns and target is not None:
            t = self._table(target)
            sel = f"{t}.{self._pk(target)[0]}" if select == "id" else select
            return f"(SELECT {sel} FROM {t} WHERE {t}.{a.join_columns[0]} = {c.bind.q}.{opk[0]}{extra})"
        jt, back, to = self.m.collection_table(owner, a)
        sel = f"{jt}.{to}" if select == "id" else select
        return f"(SELECT {sel} FROM {jt} WHERE {jt}.{back} = {c.bind.q}.{opk[0]}{extra})"

    def _resolve_id(self, block: _Block, text: str):
        """A dotted name: a column, a Coll, or None when it is not a path of this query."""
        comps = text.split(".")
        if comps[-1] == "*":
            b = block.env.get(comps[0])
            if b is not None and len(comps) == 2:
                return self._entity_columns(b, False)
            return None
        b = block.env.get(comps[0])
        if b is not None:
            if len(comps) == 1:
                if b.kind == "entity":
                    pk = self._pk(b.entity)
                    return f"{b.q}.{pk[0]}" if len(pk) == 1 else "(" + ", ".join(f"{b.q}.{c}" for c in pk) + ")"
                if b.kind == "elem":
                    return f"{b.q}.{b.value_col}"
                if b.kind == "subq":
                    return b.q
                raise Untranslatable("embeddable used as a value")
            r = self._path(block, b, comps[1:])
            if isinstance(r, Bind):
                raise Untranslatable("embeddable used as a value")
            return r
        root = block.env.default()
        env = block.env
        while root is None and env.parent is not None:
            env = env.parent
            root = env.default()
        if root is not None and root.entity is not None and self.m.attr(root.entity, comps[0]) is not None:
            r = self._path(block, root, comps)
            if isinstance(r, Bind):
                raise Untranslatable("embeddable used as a value")
            return r
        return None

    def _expr(self, toks: list[Tok], block: _Block) -> str:
        out: list[str] = []
        i, n = 0, len(toks)
        while i < n:
            t = toks[i]
            nxt = toks[i + 1] if i + 1 < n else None
            if t.kind == "grp":
                if self._is_query(t.items):
                    out.append("(" + self.statement(t.items, block.env) + ")")
                else:
                    out.append("(" + self._expr(t.items, block) + ")")
            elif t.kind == "id":
                up = t.up
                plain = "." not in t.text
                if plain and up == "NEW" and nxt is not None and nxt.kind == "id" and i + 2 < n and toks[i + 2].kind == "grp":
                    out.append(self._select_list(toks[i + 2].items, block, False))
                    i += 3
                    continue
                if plain and up == "ILIKE" and nxt is not None and nxt.kind == "grp" and len(_split(nxt.items, ",")) > 1:
                    out.append(self._call(t, nxt, block))       # Hibernate's ilike(a, b) function
                    i += 2
                    continue
                if nxt is not None and nxt.kind == "grp" and not (plain and up in KEYWORDS and up not in (
                        "LEFT", "RIGHT", "DATE", "TIME", "YEAR", "MONTH", "DAY", "HOUR", "MINUTE", "SECOND", "WEEK", "QUARTER",
                        "FIRST", "LAST", "CURRENT_DATE", "CURRENT_TIME", "CURRENT_TIMESTAMP", "LOCAL", "DATETIME", "OBJECT")):
                    out.append(self._call(t, nxt, block))
                    i += 2
                    continue
                if plain and up == "MEMBER":
                    k = i + 1
                    if k < n and toks[k].up == "OF":
                        k += 1
                    if k < n and toks[k].kind == "id":
                        c = self._resolve_id(block, toks[k].text)
                        if isinstance(c, Coll):
                            out.append("IN " + self._coll_subquery(block, c, "id"))
                            i = k + 1
                            continue
                    raise Untranslatable("MEMBER OF with something other than a collection path")
                if plain and up in KEYWORDS:
                    out.append(CAST_TYPES.get(up, t.text) if out and out[-1].upper() == "AS" and up in CAST_TYPES else t.text)
                elif plain and out and out[-1].upper() == "AS":
                    out.append(CAST_TYPES.get(up, t.text))       # CAST(x AS String), or a select alias
                else:
                    r = self._resolve_id(block, t.text)
                    if isinstance(r, Coll):
                        k = i + 1
                        neg = False
                        if k < n and toks[k].up == "IS":
                            k += 1
                            if k < n and toks[k].up == "NOT":
                                neg, k = True, k + 1
                            if k < n and toks[k].up == "EMPTY":
                                out.append(("" if neg else "NOT ") + "EXISTS " + self._coll_subquery(block, r, "1"))
                                i = k + 1
                                continue
                        raise Untranslatable("collection path used as a value")
                    if r is not None:
                        out.append(r)
                    elif not plain and ENUM_PATH.match(t.text):
                        known = self.m.constant(t.text)
                        if isinstance(known, tuple):
                            out.append("'" + known[1].replace("'", "''") + "'")
                        elif known == "enum":
                            out.append("'" + t.text.rsplit(".", 1)[-1] + "'")
                            self.note("an enum constant is written as its name (assumes it is stored as a string)")
                        else:
                            out.append("?")
                            self.note(f"the Java constant {t.text.rsplit('.', 2)[-2]}.{t.text.rsplit('.', 1)[-1]} is written as a bound value")
                    elif plain:
                        out.append(t.text)
                    else:
                        raise Untranslatable("path starts at an unknown alias")
            elif t.kind == "param":
                out.append(t.text if t.text.startswith(":") else "?")
            elif t.kind == "spel":
                inner = re.sub(r"\W+", "_", t.text).strip("_")
                out.append(":" + (inner or "spel"))
            elif t.kind == "op":
                out.append("<>" if t.text in ("!=", "^=") else t.text)
            elif t.kind == "num":
                out.append(re.sub(r"[LlDdFf]$", "", t.text))
            else:
                out.append(t.text)
            i += 1
        text = " ".join(out)
        text = re.sub(r"\s+,", ",", text)
        text = re.sub(r"\(\s+", "(", text)
        text = re.sub(r"\s+\)", ")", text)
        text = re.sub(r"\s+\.\s+", ".", text)
        return text

    def _call(self, name: Tok, args: Tok, block: _Block) -> str:
        up = name.up
        if up == "FUNCTION" or up == "FUNC":
            parts = _split(args.items, ",")
            if not parts or len(parts[0]) != 1 or parts[0][0].kind != "str":
                raise Untranslatable("FUNCTION() without a literal name")
            fname = parts[0][0].text.strip("'")
            return fname + "(" + ", ".join(self._expr(p, block) for p in parts[1:]) + ")"
        if up == "SIZE" and len(args.items) == 1 and args.items[0].kind == "id":
            c = self._resolve_id(block, args.items[0].text)
            if isinstance(c, Coll):
                return self._coll_subquery(block, c, "COUNT(*)")
        if up in ("KEY", "VALUE") and len(args.items) == 1 and args.items[0].kind == "id":
            b = block.env.get(args.items[0].text)
            if b is not None and b.kind == "elem" and (up == "VALUE" or b.key_col):
                return f"{b.q}.{b.value_col if up == 'VALUE' else b.key_col}"
        if up in UNSUPPORTED_FUNCS and "." not in name.text:
            raise Untranslatable(f"{up}() is not translated")
        if up in ("EXISTS", "IN", "ANY", "ALL", "SOME", "NOT", "AND", "OR", "ON", "WHEN", "THEN", "ELSE", "LIKE", "AS", "OVER",
                  "VALUES", "FILTER", "BY", "BETWEEN", "WHERE", "HAVING", "SELECT", "DISTINCT", "UNION", "FROM", "JOIN", "OF", "IS"):
            inner = "(" + self.statement(args.items, block.env) + ")" if self._is_query(args.items) else "(" + self._expr(args.items, block) + ")"
            return name.text + " " + inner
        if self._is_query(args.items):
            return name.text + "(" + self.statement(args.items, block.env) + ")"
        if up == "COUNT" and len(args.items) >= 1:
            core = [t for t in args.items if t.up != "DISTINCT"]
            if len(core) == 1 and core[0].kind == "id" and "." not in core[0].text:
                b = block.env.get(core[0].text)
                if b is not None and b.kind == "entity":
                    pk = self._pk(b.entity)
                    if len(pk) != 1:
                        return "COUNT(*)"
        return name.text + "(" + self._expr(args.items, block) + ")"


def _split(toks: list[Tok], sep: str) -> list[list[Tok]]:
    out, cur = [], []
    for t in toks:
        if t.kind == "op" and t.text == sep:
            out.append(cur)
            cur = []
        else:
            cur.append(t)
    out.append(cur)
    return out


_ENTITY_NAME_SPEL = re.compile(r"#\{\s*#entityName\s*\}")


def translate(jpql: str, model: Model, entity_name: str = "") -> Result:
    """JPQL or HQL as SQL over the mapped tables. Raises Untranslatable with the reason."""
    if entity_name:
        jpql = _ENTITY_NAME_SPEL.sub(entity_name, jpql)
    toks = tokenize(jpql)
    if not toks:
        raise Untranslatable("empty statement")
    tr = Translator(model)
    tr.root_entity = None
    sql = tr.statement(toks)
    head = sql.split(None, 1)[0].upper() if sql else ""
    kind = {"SELECT": "select", "UPDATE": "update", "DELETE": "delete", "INSERT": "insert"}.get(head, "other")
    return Result(sql=sql, notes=tr.notes, selected=tr.selected, fetched=tr.fetched, kind=kind,
                  root=tr.root_entity or (tr.selected[0] if tr.selected else None), assumed=tr.assumed)
