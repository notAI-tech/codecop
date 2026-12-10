"""Ecto (Elixir): `Repo.<function>` calls translated to SQL by rule.

The repository's own modules are indexed first: aliases, functions, module attributes, `schema "table" do ... end`
blocks (fields, belongs_to / has_many / has_one / many_to_many, timestamps, embeds) and `use Ecto.Repo, adapter: ...`
(which engine a repo talks to). Migrations (`create table(:t) do add :c, :type end`, `alter table`, `create index` /
`unique_index`, `drop index`; a `def down` is skipped) give the tables and their indexes too, so the sandbox can build them.

A call such as

    from(s in Site, join: m in assoc(s, :memberships), where: m.user_id == ^user.id, order_by: [desc: s.inserted_at])
    |> limit(10)
    |> Repo.all()

becomes `SELECT s0."id", ... FROM "sites" AS s0 INNER JOIN "site_memberships" AS s1 ON s1."site_id" = s0."id"
WHERE (s1."user_id" = «user.id») ORDER BY s0."inserted_at" DESC LIMIT 10`. The query may be built in a variable of
the same function, in a function of the same or another module (followed with its arguments bound), and through
pipes of the Ecto.Query macros. `^pinned` values are «values»; anything decided at run time in a structural place
(a source held in a variable that is not a query here, `order_by: ^order`, a function this reader cannot follow
that takes and returns the query) is a «run-time part» in that place, so the statement says what it does not know.
`if` / `case` choices of a query give one statement per branch (capped by `[discover] max_variants`).

Raw SQL (`Repo.query(sql, params)`) is the string itself. A call whose table cannot be told gets no SQL: it is
reported as a site with no statement and counted with the reason.
"""

from __future__ import annotations

import re
from pathlib import Path

from tree_sitter import Node

from .base import RawSite, part_text, trim
from .orm_stats import Stats
from .schema import Table

LIB = "ecto"
STATS = Stats()
TABLES: list = []

REPO_FUNCS = {"all", "one", "one!", "get", "get!", "get_by", "get_by!", "insert", "insert!", "insert_all", "update", "update!",
              "update_all", "delete", "delete!", "delete_all", "aggregate", "exists?", "stream", "preload", "query", "query!",
              "insert_or_update", "insert_or_update!", "reload", "reload!"}
QUERY_MACROS = {"where", "or_where", "select", "select_merge", "order_by", "limit", "offset", "group_by", "having",
                "or_having", "distinct", "join", "preload", "lock", "update", "exclude", "first", "last", "windows",
                "hints", "prefix", "intersect", "union", "union_all", "except", "with_cte", "reverse_order", "combinations"}
JOIN_KW = {"join": "INNER JOIN", "inner_join": "INNER JOIN", "left_join": "LEFT OUTER JOIN", "right_join": "RIGHT OUTER JOIN",
           "full_join": "FULL OUTER JOIN", "cross_join": "CROSS JOIN", "inner_lateral_join": "INNER JOIN LATERAL",
           "left_lateral_join": "LEFT OUTER JOIN LATERAL", "array_join": "ARRAY JOIN", "left_array_join": "LEFT ARRAY JOIN"}
JOIN_QUAL = {"inner": "INNER JOIN", "left": "LEFT OUTER JOIN", "right": "RIGHT OUTER JOIN", "full": "FULL OUTER JOIN",
             "cross": "CROSS JOIN", "inner_lateral": "INNER JOIN LATERAL", "left_lateral": "LEFT OUTER JOIN LATERAL",
             "array": "ARRAY JOIN", "left_array": "LEFT ARRAY JOIN"}
BINOP = {"==": "=", "!=": "<>", ">": ">", "<": "<", ">=": ">=", "<=": "<=", "and": "AND", "or": "OR", "&&": "AND",
         "||": "OR", "+": "+", "-": "-", "*": "*", "/": "/"}
AGG = {"count": "count", "sum": "sum", "avg": "avg", "min": "min", "max": "max", "coalesce": "coalesce",
       "lower": "lower", "upper": "upper", "length": "length"}
ECTO_TYPES = {"string": "varchar(255)", "text": "text", "integer": "integer", "bigint": "bigint", "id": "bigint",
              "serial": "serial", "bigserial": "bigserial", "boolean": "boolean", "float": "double precision",
              "decimal": "numeric", "binary": "bytea", "binary_id": "uuid", "uuid": "uuid", "date": "date",
              "time": "time", "naive_datetime": "timestamp", "naive_datetime_usec": "timestamp",
              "utc_datetime": "timestamp", "utc_datetime_usec": "timestamp", "timestamptz": "timestamptz",
              "map": "jsonb", "jsonb": "jsonb", "json": "json", "citext": "citext", "inet": "inet", "smallint": "smallint"}
LOOP_FUNCS = re.compile(r"^(?:Enum|Stream|Task|Flow)\.(?:each|map|flat_map|reduce|reduce_while|filter|map_reduce|"
                        r"each_while|async_stream|chunk_every|with_index|zip|into|scan|transform)$")

DEFAULT_MAX_VARIANTS = 8
DEFAULT_FOLLOW_DEPTH = 6        # functions followed from one call to find its query
SETTINGS = {"max_variants": DEFAULT_MAX_VARIANTS, "ecto_follow_depth": DEFAULT_FOLLOW_DEPTH}


def apply_settings(settings: dict | None) -> None:
    settings = settings or {}
    SETTINGS["max_variants"] = int(settings.get("max_variants", DEFAULT_MAX_VARIANTS))
    SETTINGS["ecto_follow_depth"] = int(settings.get("ecto_follow_depth", DEFAULT_FOLLOW_DEPTH))


# ---------------------------------------------------------------------------------------------- syntax helpers
def t(n: Node | None) -> str:
    return n.text.decode("utf-8", "replace") if n is not None else ""


def kids(n: Node | None) -> list[Node]:
    return [c for c in n.named_children if c.type != "comment"] if n is not None else []


def strip(n: Node | None) -> Node | None:
    while n is not None and n.type in ("block",) and len(kids(n)) == 1:
        n = kids(n)[0]
    return n


def op(n: Node) -> str:
    o = n.child_by_field_name("operator")
    return t(o) if o is not None else ""


def call_target(n: Node) -> tuple[str, str]:
    """('Mod.Path' or '' for a local call, function name)."""
    tg = n.child_by_field_name("target")
    if tg is None:
        return "", ""
    if tg.type == "identifier":
        return "", t(tg)
    if tg.type == "dot":
        left, right = tg.child_by_field_name("left"), tg.child_by_field_name("right")
        return t(left), t(right)
    return "", ""


def call_args(n: Node) -> tuple[list[Node], dict[str, Node], Node | None]:
    """(positional arguments, keyword arguments in a trailing keyword list, do block)."""
    pos: list[Node] = []
    kw: dict[str, Node] = {}
    do = None
    for c in n.named_children:
        if c.type == "arguments":
            for a in kids(c):
                if a.type == "keywords":
                    for k, v in pairs(a):
                        kw[k] = v
                else:
                    pos.append(a)
        elif c.type == "do_block":
            do = c
    return pos, kw, do


def kw_list(n: Node) -> list[tuple[str, Node]]:
    """The trailing keyword arguments of a call in source order, repeated keys kept (`where:` twice in a `from`)."""
    out: list[tuple[str, Node]] = []
    for c in n.named_children:
        if c.type == "arguments":
            for a in kids(c):
                if a.type == "keywords":
                    out.extend(pairs(a))
    return out


def pairs(n: Node | None) -> list[tuple[str, Node]]:
    """`[a: x, b: y]` / `a: x, b: y` as (key, value) in order."""
    out: list[tuple[str, Node]] = []
    if n is None:
        return out
    if n.type == "list":
        for c in kids(n):
            if c.type == "keywords":
                out.extend(pairs(c))
            elif c.type == "tuple" and len(kids(c)) == 2 and kids(c)[0].type == "atom":
                out.append((t(kids(c)[0])[1:], kids(c)[1]))
        return out
    if n.type == "keywords":
        for p in kids(n):
            if p.type == "pair":
                k, v = p.child_by_field_name("key"), p.child_by_field_name("value")
                if k is not None and v is not None:
                    out.append((t(k).strip().rstrip(":").strip().strip('"'), v))
    return out


def string_text(n: Node | None) -> tuple[str, bool] | None:
    """(text, has_interpolation) of a string, heredoc or ~s/~S sigil; interpolations as «expr»."""
    if n is None:
        return None
    if n.type == "sigil":
        name = n.child_by_field_name("sigil_name") if hasattr(n, "child_by_field_name") else None
        nm = t(name) if name is not None else ""
        if nm not in ("s", "S", ""):
            return None
    elif n.type not in ("string", "charlist"):
        return None
    out, interp = [], False
    for c in n.named_children:
        if c.type == "quoted_content":
            out.append(t(c))
        elif c.type == "escape_sequence":
            e = t(c)
            out.append({"\\n": "\n", "\\t": "\t", '\\"': '"', "\\\\": "\\"}.get(e, e[1:]))
        elif c.type == "interpolation":
            interp = True
            out.append("«" + part_text(t(c)[2:-1]).replace("»", ">") + "»")
    return "".join(out), interp


def mark(text: str) -> str:
    return "«" + part_text(text).replace("»", ">").replace("«", "<") + "»"


def q_ident(name: str) -> str:
    if name.startswith("«"):
        return name
    return '"' + name.replace('"', '""') + '"'


def q_table(name: str) -> str:
    return ".".join(q_ident(p) for p in name.split(".")) if not name.startswith("«") else name


def underscore(name: str) -> str:
    last = name.split(".")[-1]
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", last).lower()


# ---------------------------------------------------------------------------------------------- module index
class Assoc:
    __slots__ = ("kind", "name", "target", "fk", "through", "join_through", "join_keys", "references")

    def __init__(self, kind, name, target, fk="", through=None, join_through="", join_keys=None, references="id"):
        self.kind, self.name, self.target, self.fk = kind, name, target, fk
        self.through, self.join_through, self.join_keys, self.references = through, join_through, join_keys, references


class Mod:
    def __init__(self, name: str, f, node: Node):
        self.name, self.f, self.node = name, f, node
        self.aliases: dict[str, str] = {}
        self.attrs: dict[str, Node] = {}
        self.fns: dict[str, list[Node]] = {}
        self.table: str | None = None
        self.prefix = ""
        self.fields: dict[str, tuple[str, str]] = {}   # field -> (column, ecto type text)
        self.pk: list[str] = ["id"]
        self.assocs: dict[str, Assoc] = {}
        self.casts: dict[str, list[str]] = {}         # function name -> fields its cast() takes
        self.clickhouse_schema = False
        self.repo_engine: str | None = None
        self.schema_line = 0

    def columns(self) -> list[str]:
        return [c for c, _ in self.fields.values()]


class Index:
    def __init__(self):
        self.mods: dict[str, Mod] = {}
        self.by_last: dict[str, list[Mod]] = {}
        self.assoc_by_name: dict[str, list[tuple[Mod, Assoc]]] = {}

    # -- building
    def add_file(self, f) -> None:
        for n in kids(f.root):
            self._visit(f, n, None)

    def _visit(self, f, n: Node, parent: Mod | None) -> None:
        if n.type != "call":
            return
        mod_name, fn = call_target(n)
        if mod_name or fn != "defmodule":
            return
        pos, _kw, do = call_args(n)
        if not pos or do is None:
            return
        name = t(pos[0])
        if parent is not None:
            name = name.replace("__MODULE__", parent.name)
            if not name.startswith(parent.name + "."):
                short = name.split(".")[0]
                full = parent.name + "." + name
                parent.aliases.setdefault(short, parent.name + "." + short)
                name = full
        m = Mod(name, f, do)
        if parent is not None:
            m.aliases.update(parent.aliases)
        self.mods[name] = m
        self.by_last.setdefault(name.split(".")[-1], []).append(m)
        for c in kids(do):
            if c.type == "call" and call_target(c) == ("", "defmodule"):
                self._visit(f, c, m)
        self._read_body(m, do)

    def _read_body(self, m: Mod, do: Node) -> None:
        stack = list(reversed(kids(do)))
        while stack:
            c = stack.pop()
            if c.type == "call":
                mn, fn = call_target(c)
                if mn == "" and fn == "defmodule":
                    continue
                if mn == "" and fn == "alias":
                    self._alias(m, c)
                    continue
                if mn == "" and fn in ("def", "defp"):
                    self._def(m, c)
                    continue
                if mn == "" and fn == "use":
                    pos, kw, _ = call_args(c)
                    if pos and t(pos[0]) == "Ecto.Repo":
                        m.repo_engine = engine_of_adapter(t(kw.get("adapter")))
                    continue
                if mn == "" and fn == "schema":
                    self._schema(m, c)
                    continue
                if mn == "" and fn in ("if", "unless", "quote", "do", "for"):
                    _p, _k, d = call_args(c)
                    if d is not None:
                        stack.extend(reversed(kids(d)))
                    continue
            elif c.type == "unary_operator" and op(c) == "@":
                inner = c.child_by_field_name("operand")
                if inner is not None and inner.type == "call":
                    _, an = call_target(inner)
                    pos, _k, _d = call_args(inner)
                    if pos:
                        m.attrs[an] = pos[0]

    def _alias(self, m: Mod, c: Node) -> None:
        pos, kw, _ = call_args(c)
        if not pos:
            return
        a = pos[0]
        if a.type == "dot" and a.child_by_field_name("right") is not None and a.child_by_field_name("right").type == "tuple":
            base = t(a.child_by_field_name("left")).replace("__MODULE__", m.name)
            for x in kids(a.child_by_field_name("right")):
                full = base + "." + t(x)
                m.aliases[t(x).split(".")[-1]] = full
            return
        full = t(a).replace("__MODULE__", m.name)
        if "as" in kw:
            m.aliases[t(kw["as"])] = full
        else:
            m.aliases[full.split(".")[-1]] = full

    def _def(self, m: Mod, c: Node) -> None:
        pos, _kw, _ = call_args(c)
        if not pos:
            return
        head = pos[0]
        if head.type == "binary_operator" and op(head) == "when":
            head = head.child_by_field_name("left")
        if head is None:
            return
        name = t(head) if head.type == "identifier" else call_target(head)[1] if head.type == "call" else ""
        if name:
            m.fns.setdefault(name, []).append(c)
        # cast(attrs, [...]) inside a changeset function
        for n in walk(c):
            if n.type == "call" and call_target(n)[1] == "cast":
                p, _k, _d = call_args(n)
                for a in p:
                    fields = self.atom_list(m, a)
                    if fields:
                        m.casts.setdefault(name, [])
                        m.casts[name].extend(x for x in fields if x not in m.casts[name])
                        break

    def atom_list(self, m: Mod, a: Node | None, depth: int = 0) -> list[str] | None:
        if a is None or depth > 3:
            return None
        if a.type == "list":
            items = kids(a)
            if items and all(i.type == "atom" for i in items):
                return [t(i)[1:] for i in items]
            return None
        if a.type == "unary_operator" and op(a) == "@":
            inner = a.child_by_field_name("operand")
            name = call_target(inner)[1] if inner is not None and inner.type == "call" else t(inner)
            return self.atom_list(m, m.attrs.get(name), depth + 1)
        if a.type == "binary_operator" and op(a) == "++":
            l1 = self.atom_list(m, a.child_by_field_name("left"), depth + 1)
            l2 = self.atom_list(m, a.child_by_field_name("right"), depth + 1)
            if l1 is not None and l2 is not None:
                return l1 + l2
        if a.type == "sigil":
            sn = a.child_by_field_name("sigil_name")
            if sn is not None and t(sn) == "w":
                body = "".join(t(x) for x in a.named_children if x.type == "quoted_content")
                return body.split()
        return None

    def _schema(self, m: Mod, c: Node) -> None:
        pos, _kw, do = call_args(c)
        if not pos or do is None:
            return
        st = string_text(pos[0])
        if st is None or st[1]:
            return
        m.table = st[0]
        m.schema_line = c.start_point[0] + 1
        pkattr = m.attrs.get("primary_key")
        if pkattr is not None:
            if t(pkattr) == "false":
                m.pk = []
            elif pkattr.type == "tuple" and kids(pkattr) and kids(pkattr)[0].type == "atom":
                pkname = t(kids(pkattr)[0])[1:]
                m.pk = [pkname]
                m.fields[pkname] = (pkname, t(kids(pkattr)[1]) if len(kids(pkattr)) > 1 else ":id")
        elif "id" not in m.fields:
            m.fields["id"] = ("id", ":id")
        pre = m.attrs.get("schema_prefix")
        if pre is not None and string_text(pre):
            m.prefix = string_text(pre)[0]
        for s in kids(do):
            if s.type == "identifier" and t(s) == "timestamps":
                s_fields = [("inserted_at", ":naive_datetime"), ("updated_at", ":naive_datetime")]
                for f_, ty in s_fields:
                    m.fields[f_] = (f_, ty)
                continue
            if s.type != "call":
                continue
            mn, fn = call_target(s)
            if mn:
                continue
            p, kw, _d = call_args(s)
            if fn == "timestamps":
                ins = t(kw.get("inserted_at"))[1:] if "inserted_at" in kw and t(kw["inserted_at"]) != "false" else ("" if "inserted_at" in kw else "inserted_at")
                upd = t(kw.get("updated_at"))[1:] if "updated_at" in kw and t(kw["updated_at"]) != "false" else ("" if "updated_at" in kw else "updated_at")
                ty = t(kw.get("type")) or ":naive_datetime"
                for x in (ins, upd):
                    if x:
                        m.fields[x] = (x, ty)
                continue
            if not p or p[0].type != "atom":
                continue
            name = t(p[0])[1:]
            if fn == "field":
                if t(kw.get("virtual")) == "true":
                    continue
                ty = t(p[1]) if len(p) > 1 else ":string"
                if ty == "Ch" or ty.startswith("Ch,"):
                    m.clickhouse_schema = True
                col = t(kw["source"])[1:] if "source" in kw else name
                m.fields[name] = (col, ty)
            elif fn in ("embeds_one", "embeds_many"):
                m.fields[name] = (name, ":map")
            elif fn == "belongs_to" and len(p) > 1:
                fk = t(kw["foreign_key"])[1:] if "foreign_key" in kw else name + "_id"
                if t(kw.get("define_field")) != "false":
                    m.fields[fk] = (fk, t(kw.get("type")) or ":id")
                refs = t(kw["references"])[1:] if "references" in kw else "id"
                m.assocs[name] = Assoc("belongs_to", name, self.resolve(m, t(p[1])), fk, references=refs)
            elif fn in ("has_many", "has_one"):
                if "through" in kw:
                    thr = [t(x)[1:] for x in kids(kw["through"]) if x.type == "atom"]
                    m.assocs[name] = Assoc(fn, name, "", through=thr)
                elif len(p) > 1:
                    fk = t(kw["foreign_key"])[1:] if "foreign_key" in kw else underscore(m.name) + "_id"
                    m.assocs[name] = Assoc(fn, name, self.resolve(m, t(p[1])), fk)
            elif fn == "many_to_many" and len(p) > 1:
                jt = kw.get("join_through")
                jts = string_text(jt) if jt is not None else None
                jtable = jts[0] if jts and not jts[1] else ("@mod:" + self.resolve(m, t(jt)) if jt is not None else "")
                keys = pairs(kw["join_keys"]) if "join_keys" in kw else None
                m.assocs[name] = Assoc("many_to_many", name, self.resolve(m, t(p[1])), join_through=jtable,
                                       join_keys=[(k, t(v)[1:]) for k, v in keys] if keys else None)

    def finish(self) -> None:
        for m in self.mods.values():
            for a in m.assocs.values():
                self.assoc_by_name.setdefault(a.name, []).append((m, a))
        self._wrappers()

    def _wrappers(self) -> None:
        """A project's own repo module that calls through to an `Ecto.Repo` module (a scoping or logging wrapper whose
        functions delegate, `defdelegate ..., to:` or generated in a `for`) is a repo of that engine: its callers' Repo.all
        and Repo.insert are statements. Named ...Repo, or defining a repo function itself."""
        for m in list(self.mods.values()):
            if m.repo_engine is not None or not (m.name.endswith("Repo") or REPO_FUNCS & set(m.fns)):
                continue
            for n in walk(m.node):
                target = None
                if n.type == "call":
                    mn, fn = call_target(n)
                    if fn == "defdelegate":
                        to = call_args(n)[1].get("to")
                        target = t(to) if to is not None else None
                    elif mn:
                        target = mn
                rm = self.mods.get(self.resolve(m, target)) if target else None
                if rm is not None and rm is not m and rm.repo_engine is not None:
                    m.repo_engine = rm.repo_engine
                    break

    # -- lookup
    def resolve(self, m: Mod | None, name: str) -> str:
        name = name.strip()
        if m is not None:
            name = name.replace("__MODULE__", m.name)
            first, _, rest = name.partition(".")
            if first in m.aliases:
                return m.aliases[first] + ("." + rest if rest else "")
            parts = m.name.split(".")
            for i in range(len(parts), 0, -1):
                cand = ".".join(parts[:i]) + "." + name
                if cand in self.mods:
                    return cand
        if name in self.mods:
            return name
        cands = self.by_last.get(name.split(".")[-1], [])
        if len(cands) == 1 and cands[0].name.endswith(name):
            return cands[0].name
        return name

    def mod(self, m: Mod | None, name: str) -> Mod | None:
        return self.mods.get(self.resolve(m, name))

    def table_of(self, mod: Mod) -> str:
        return (mod.prefix + "." if mod.prefix else "") + (mod.table or "")


def walk(n: Node):
    stack = [n]
    while stack:
        x = stack.pop()
        yield x
        stack.extend(reversed(x.children))


def engine_of_adapter(text: str) -> str:
    low = text.lower()
    if "postgres" in low:
        return "postgres"
    if "clickhouse" in low or re.search(r"\bch\b", low):
        return "clickhouse"
    if "myxql" in low or "mysql" in low:
        return "mysql"
    if "sqlite" in low:
        return "sqlite"
    if "tds" in low:
        return "mssql"
    return ""


# ---------------------------------------------------------------------------------------------- queries
class Unknown(Exception):
    """The call's table cannot be told: no SQL."""


class Q:
    def __init__(self):
        self.srcs: list[dict] = []        # {alias, sql, mod}
        self.joins: list[str] = []
        self.named: dict[str, int] = {}
        self.where: list[tuple[str, str]] = []
        self.select: str | None = None
        self.select_merge: list[str] = []
        self.distinct = ""
        self.order: list[str] = []
        self.group: list[str] = []
        self.having: list[str] = []
        self.limit: str | None = None
        self.offset: str | None = None
        self.lock = ""
        self.update: list[str] = []
        self.preload: list[str] = []
        self.notes: list[str] = []
        self.runtime = 0
        self.followed: list[str] = []

    def copy(self) -> "Q":
        q = Q()
        for k, v in self.__dict__.items():
            setattr(q, k, list(v) if isinstance(v, list) else dict(v) if isinstance(v, dict) else v)
        q.srcs = [dict(s) for s in self.srcs]
        return q

    def add_src(self, sql: str, mod: Mod | None) -> int:
        i = len(self.srcs)
        self.srcs.append({"alias": f"s{i}", "sql": sql, "mod": mod})
        return i

    @property
    def root_mod(self) -> Mod | None:
        return self.srcs[0]["mod"] if self.srcs else None


class Scope:
    __slots__ = ("f", "m", "fn", "env", "depth", "stack")

    def __init__(self, f, m: Mod | None, fn: Node | None, env: dict | None = None, depth: int = 0, stack=()):
        self.f, self.m, self.fn, self.env, self.depth, self.stack = f, m, fn, env or {}, depth, stack


class Ecto:
    def __init__(self, ix: Index):
        self.ix = ix

    # ---- sources
    def from_mod(self, mod: Mod) -> Q:
        q = Q()
        q.add_src(q_table(self.ix.table_of(mod)), mod)
        return q

    def from_table(self, name: str) -> Q:
        q = Q()
        q.add_src(q_table(name), None)
        return q

    def source(self, node: Node, sc: Scope) -> list[Q]:
        """Queries a source expression stands for (`Site`, `"sites"`, a query in a variable, a function's result)."""
        return self.query(node, sc)

    # ---- the evaluator: alternatives of a query expression
    def query(self, node: Node | None, sc: Scope, piped: list[Q] | None = None) -> list[Q]:
        node = strip(node)
        if node is None or sc.depth > SETTINGS["ecto_follow_depth"] * 4:
            return []
        typ = node.type
        if typ == "alias":
            mod = self.ix.mod(sc.m, t(node))
            if mod is not None and mod.table:
                return [self.from_mod(mod)]
            return []
        if typ in ("string", "sigil"):
            st = string_text(node)
            if st and st[0] and re.fullmatch(r"[\w.«»]+", st[0]):
                return [self.from_table(st[0])]
            return []
        if typ == "tuple":
            items = kids(node)
            if len(items) == 2:
                st = string_text(items[0])
                mod = self.ix.mod(sc.m, t(items[1])) if items[1].type == "alias" else None
                if st and not st[1]:
                    q = Q()
                    q.add_src(q_table(st[0]), mod)
                    return [q]
            return []
        if typ == "binary_operator" and op(node) == "|>":
            left = self.query(node.child_by_field_name("left"), sc)
            right = node.child_by_field_name("right")
            if not left:
                return []
            if right is not None and right.type == "call":
                return self.call(right, sc, left)
            return []
        if typ == "identifier":
            return self.var(node, sc)
        if typ == "unary_operator" and op(node) == "@" and sc.m is not None:
            inner = node.child_by_field_name("operand")
            name = call_target(inner)[1] if inner is not None and inner.type == "call" else t(inner)
            val = sc.m.attrs.get(name)
            return self.query(val, self.sub(sc)) if val is not None else []
        if typ == "call":
            mn, fn = call_target(node)
            if mn == "" and fn in ("if", "unless", "case", "cond", "with"):
                return self.branches(node, sc)
            return self.call(node, sc, piped)
        return []

    def sub(self, sc: Scope, **kw) -> Scope:
        return Scope(kw.get("f", sc.f), kw.get("m", sc.m), kw.get("fn", sc.fn), kw.get("env", sc.env), sc.depth + 1,
                     kw.get("stack", sc.stack))

    def branches(self, node: Node, sc: Scope) -> list[Q]:
        """`if` / `case` / `cond` choosing a query: one alternative per branch that gives one."""
        out: list[Q] = []
        mn, fn = call_target(node)
        pos, kw, do = call_args(node)
        bodies: list[Node] = []
        if do is not None:
            for c in kids(do):
                if c.type == "stab_clause":
                    b = c.child_by_field_name("right")
                    if b is not None:
                        bodies.append(b)
                elif c.type == "else_block":
                    bodies.extend(kids(c)[-1:] if not any(x.type == "stab_clause" for x in kids(c)) else
                                  [x.child_by_field_name("right") for x in kids(c) if x.type == "stab_clause" and x.child_by_field_name("right") is not None])
            if fn in ("if", "unless"):
                body = [c for c in kids(do) if c.type not in ("else_block", "stab_clause")]
                if body:
                    bodies.insert(0, body[-1])
                if not any(c.type == "else_block" for c in kids(do)):
                    bodies.append(None)       # no else: nil, not a query
        for k in ("do", "else"):
            if k in kw:
                bodies.append(kw[k])
        for b in bodies:
            if b is None:
                continue
            last = kids(b)[-1] if b.type in ("body", "block") and kids(b) else b
            for q in self.query(last, self.sub(sc)):
                out.append(q)
        if len(out) > 1:
            for q in out:
                q.notes.append(f"one of {len(out)} branches of `{fn}`")
        return out[: SETTINGS["max_variants"]]

    def var(self, node: Node, sc: Scope) -> list[Q]:
        name = t(node)
        found = self.assignment(node, name, sc)
        if found is not None:
            return self.query(found, self.sub(sc))
        if name in sc.env:
            v = sc.env[name]
            if isinstance(v, list):
                return [q.copy() for q in v]
            if isinstance(v, tuple):
                node2, sc2 = v
                return self.query(node2, sc2)
        return []

    def assignment(self, use: Node, name: str, sc: Scope) -> Node | None:
        """The right side of the last `name = ...` before `use`, at the use's block level or an enclosing one."""
        n = use
        while n is not None and n is not sc.fn:
            p = n.parent
            if p is None:
                break
            if p.type in ("do_block", "body", "block", "stab_clause", "source"):
                prev = []
                for c in p.named_children:
                    if c.start_byte >= n.start_byte:
                        break
                    prev.append(c)
                for c in reversed(prev):
                    if c.type == "binary_operator" and op(c) == "=":
                        left = c.child_by_field_name("left")
                        if left is not None and left.type == "identifier" and t(left) == name:
                            return c.child_by_field_name("right")
                        # `%{a: x} = ...` and other patterns: not followed
            if p.type == "call" and call_target(p)[1] in ("def", "defp"):
                break
            n = p
        return None

    def fn_body(self, clause: Node) -> tuple[list[Node], Node | None]:
        """(parameter nodes, last expression) of a def clause."""
        pos, kw, do = call_args(clause)
        head = pos[0] if pos else None
        if head is not None and head.type == "binary_operator" and op(head) == "when":
            head = head.child_by_field_name("left")
        params: list[Node] = []
        if head is not None and head.type == "call":
            params, _k, _d = call_args(head)
        body = None
        if do is not None:
            stmts = [c for c in kids(do) if c.type not in ("rescue_block", "after_block", "catch_block", "else_block")]
            body = stmts[-1] if stmts else None
        elif "do" in kw:
            body = kw["do"]
        return params, body

    def follow(self, mod: Mod, fname: str, args: list, sc: Scope) -> list[Q]:
        """A function of the repository that returns a query: its last expression, with the arguments bound."""
        clauses = mod.fns.get(fname) or []
        key = (mod.name, fname)
        if not clauses or key in sc.stack or sc.depth > SETTINGS["ecto_follow_depth"] * 4 or len(sc.stack) >= SETTINGS["ecto_follow_depth"]:
            return []
        out: list[Q] = []
        for clause in clauses:
            params, body = self.fn_body(clause)
            if body is None:
                continue
            env: dict = {}
            for i, p in enumerate(params):
                if p.type == "binary_operator" and op(p) == "\\\\":
                    default = p.child_by_field_name("right")
                    p = p.child_by_field_name("left")
                    if i >= len(args):
                        if p is not None and p.type == "identifier":
                            env[t(p)] = (default, sc)
                        continue
                elif p.type == "binary_operator" and op(p) == "=":
                    p = p.child_by_field_name("right") if p.child_by_field_name("right").type == "identifier" else p.child_by_field_name("left")
                if p is None or p.type != "identifier" or i >= len(args):
                    continue
                a = args[i]
                env[t(p)] = a if isinstance(a, list) else (a, sc)
            got = self.query(body, Scope(mod.f, mod, clause, env, sc.depth + 1, sc.stack + (key,)))
            for q in got:
                q.followed.append(f"{mod.name}.{fname}")
                if len(clauses) > 1:
                    q.notes.append(f"{mod.name}.{fname} has {len(clauses)} clauses; each that builds a query is a variant")
            out.extend(got)
            if len(out) >= SETTINGS["max_variants"]:
                break
        return out[: SETTINGS["max_variants"]]

    def call(self, node: Node, sc: Scope, piped: list[Q] | None) -> list[Q]:
        mn, fn = call_target(node)
        pos, kw, _do = call_args(node)
        args: list = ([piped] if piped is not None else []) + pos
        if kw:
            args.append(("kw", kw))
        if mn in ("", "Ecto.Query", "Query") and fn == "from":
            return self.from_(pos, kw_list(node), sc, piped)
        if mn in ("", "Ecto.Query", "Query") and fn == "subquery":
            inner = self.arg_query(args[0], sc) if args else []
            out = []
            for q in inner:
                s = Q()
                s.add_src("(" + self.select_sql(q) + ")", None)
                s.notes.extend(q.notes)
                s.runtime += q.runtime
                out.append(s)
            return out
        if mn in ("", "Ecto", "Ecto.Query", "Query") and fn == "assoc" and len(pos) >= 2 and piped is None:
            return self.assoc_query(pos[0], pos[1], sc)
        if mn in ("", "Ecto.Query", "Query") and fn in QUERY_MACROS:
            if not args:
                return []
            base = self.arg_query(args[0], sc)
            if not base:
                return []
            rest = args[1:]
            out = []
            for q in base:
                q2 = q.copy()
                self.macro(q2, fn, rest, sc)
                out.append(q2)
            return out
        # a function of the repository
        target: Mod | None = None
        if mn == "":
            target = sc.m
            if target is not None and fn not in target.fns:
                target = None
        else:
            target = self.ix.mod(sc.m, mn)
        if target is not None and fn in target.fns:
            got = self.follow(target, fn, args, sc)
            if got:
                return got
        # A function this reader cannot follow that is handed the query (Enum.reduce(filters, q, ...), a filter
        # helper in a library): the query, plus what it adds as a run-time part.
        if piped is not None and piped:
            if mn in ("Repo",) or mn.endswith("Repo"):
                return []
            out = []
            for q in piped:
                q2 = q.copy()
                q2.where.append(("AND", mark(t(node))))
                q2.runtime += 1
                q2.notes.append(f"{(mn + '.') if mn else ''}{fn}(...) changes the query at run time")
                out.append(q2)
            return out
        if mn == "Enum" and fn in ("reduce", "reduce_while") and len(pos) >= 2:
            base = self.query(pos[1], self.sub(sc))
            out = []
            for q in base:
                q2 = q.copy()
                q2.where.append(("AND", mark(t(node))))
                q2.runtime += 1
                q2.notes.append("Enum.reduce adds conditions at run time")
                out.append(q2)
            return out
        return []

    def arg_query(self, a, sc: Scope) -> list[Q]:
        if isinstance(a, list):
            return [q.copy() for q in a]
        if isinstance(a, tuple):
            return []
        return self.query(a, self.sub(sc))

    # ---- from / macros
    def from_(self, pos: list[Node], kw: dict[str, Node], sc: Scope, piped: list[Q] | None) -> list[Q]:
        binding_names: list[str] = []
        src_node = None
        if piped is not None:
            bases = [q.copy() for q in piped]
            first = pos[0] if pos else None
        else:
            first = pos[0] if pos else None
            bases = None
        if first is not None and first.type == "binary_operator" and op(first) == "in":
            left, src_node = first.child_by_field_name("left"), first.child_by_field_name("right")
            if left is not None:
                if left.type == "list":
                    binding_names = [t(x) for x in kids(left)]
                else:
                    binding_names = [t(left)]
        elif first is not None and piped is None:
            src_node = first
        if src_node is not None and src_node.type == "unary_operator" and op(src_node) == "^":
            src_node = src_node.child_by_field_name("operand")
        if bases is None:
            bases = self.query(src_node, self.sub(sc)) if src_node is not None else []
            if not bases:
                if src_node is None:
                    return []
                raise_unknown = src_node.type in ("identifier", "call", "unary_operator")
                if not raise_unknown:
                    return []
                q = Q()
                q.add_src(mark(t(src_node)), None)       # the source is decided at run time
                q.runtime += 1
                q.notes.append(f"the source `{trim(t(src_node), 60)}` is decided at run time")
                bases = [q]
        out = []
        for q in bases:
            q = q.copy()
            env = {}
            for i, b in enumerate(binding_names):
                if b and b != "_" and b != "...":
                    env[b] = i
            if binding_names and binding_names[-1] not in ("_", "...") and "..." in binding_names:
                env[binding_names[-1]] = len(q.srcs) - 1
            ordered = kw if isinstance(kw, list) else list(kw.items())
            last_join = None
            for k, v in ordered:
                if k in JOIN_KW:
                    last_join = self.join(q, JOIN_KW[k], v, env, sc)
                elif k == "on" and last_join is not None:
                    q.joins[last_join] += " ON " + self.expr(v, q, env, sc)
                elif k == "as":
                    idx = len(q.srcs) - 1 if last_join is not None else 0
                    q.named[t(v).lstrip(":")] = idx
                else:
                    self.clause(q, k, v, env, sc)
            for i, j in enumerate(q.joins):
                if " ON " not in j and not j.startswith(("CROSS", "ARRAY", "LEFT ARRAY")):
                    q.joins[i] = j + " ON TRUE"
            out.append(q)
        return out

    def bindings(self, q: Q, node: Node | None) -> dict[str, int]:
        env: dict[str, int] = {}
        if node is None or node.type != "list":
            return env
        items = kids(node)
        names = []
        for x in items:
            if x.type == "keywords":
                for k, v in pairs(x):
                    if k in q.named:
                        env[t(v)] = q.named[k]
                continue
            if x.type == "tuple" and len(kids(x)) == 2:
                k = t(kids(x)[0]).lstrip(":")
                if k in q.named:
                    env[t(kids(x)[1])] = q.named[k]
                continue
            names.append(t(x))
        if "..." in names:
            i = names.index("...")
            for j, nm in enumerate(names[:i]):
                env[nm] = j
            tail = names[i + 1:]
            for j, nm in enumerate(tail):
                env[nm] = len(q.srcs) - len(tail) + j
        else:
            for j, nm in enumerate(names):
                if j < len(q.srcs):
                    env[nm] = j
        return env

    def macro(self, q: Q, fn: str, rest: list, sc: Scope) -> None:
        kw = {}
        pos = []
        for a in rest:
            if isinstance(a, tuple) and a and a[0] == "kw":
                kw = a[1]
            else:
                pos.append(a)
        if fn == "join":
            qual = t(pos[0]).lstrip(":") if pos else "inner"
            env = self.bindings(q, pos[1]) if len(pos) > 1 else {}
            expr = pos[2] if len(pos) > 2 else None
            if expr is None:
                return
            idx = self.join(q, JOIN_QUAL.get(qual, "INNER JOIN"), expr, env, sc)
            if idx is not None:
                if "on" in kw:
                    q.joins[idx] += " ON " + self.expr(kw["on"], q, env, sc)
                elif not q.joins[idx].startswith(("CROSS", "ARRAY", "LEFT ARRAY")) and " ON " not in q.joins[idx]:
                    q.joins[idx] += " ON TRUE"
                if "as" in kw:
                    q.named[t(kw["as"]).lstrip(":")] = len(q.srcs) - 1
            return
        if fn in ("first", "last"):
            pk = (q.root_mod.pk if q.root_mod else []) or ["id"]
            field = t(pos[0]).lstrip(":") if pos else pk[0]
            q.order = [f"{q.srcs[0]['alias']}.{q_ident(field)}" + (" DESC" if fn == "last" else "")]
            q.limit = "1"
            return
        if fn in ("preload", "exclude", "windows", "hints", "reverse_order"):
            if fn == "preload" and pos:
                q.preload.extend(self.preload_names(pos[-1]))
            if fn == "exclude":
                what = t(pos[0]).lstrip(":") if pos else ""
                if what in ("where", "order_by", "select", "limit", "offset", "preload", "group_by"):
                    setattr(q, {"order_by": "order", "group_by": "group"}.get(what, what), [] if what in ("where", "order_by", "group_by", "preload") else None)
            return
        if fn == "prefix":
            return
        if fn in ("union", "union_all", "intersect", "except", "with_cte", "combinations"):
            q.notes.append(f"{fn}(...) is not written out")
            q.runtime += 1
            q.where.append(("AND", mark(fn + "(...)")))
            return
        env = self.bindings(q, pos[0]) if len(pos) > 1 and pos[0] is not None and not isinstance(pos[0], (list, tuple)) and pos[0].type == "list" else {}
        val = pos[1] if len(pos) > 1 and env is not None and pos[0] is not None and not isinstance(pos[0], (list, tuple)) and pos[0].type == "list" else (pos[0] if pos else None)
        if val is None and kw:
            # `where(q, foo: ^x)` keyword filters, `update(q, set: [...])`
            if fn in ("where", "or_where"):
                conds = [f"{q.srcs[0]['alias']}.{q_ident(self.col(q, 0, k))} = {self.value(v, q, {}, sc)}" for k, v in kw.items()]
                q.where.append(("OR" if fn == "or_where" else "AND", " AND ".join(conds)))
                return
            if fn == "update":
                self.clause(q, "update", kw, {}, sc)
                return
            return
        if val is None:
            return
        if val.type == "keywords" and fn in ("where", "or_where"):
            conds = [f"{q.srcs[0]['alias']}.{q_ident(self.col(q, 0, k))} = {self.value(v, q, env, sc)}" for k, v in pairs(val)]
            q.where.append(("OR" if fn == "or_where" else "AND", " AND ".join(conds)))
            return
        self.clause(q, fn, val, env, sc)

    def clause(self, q: Q, k: str, v, env: dict, sc: Scope) -> None:
        if k in ("where", "or_where"):
            if isinstance(v, Node) and v.type == "list" and any(x.type == "keywords" for x in kids(v)):
                conds = [f"{q.srcs[0]['alias']}.{q_ident(self.col(q, 0, a))} = {self.value(b, q, env, sc)}" for a, b in pairs(v)]
                q.where.append(("OR" if k == "or_where" else "AND", " AND ".join(conds)))
            else:
                q.where.append(("OR" if k == "or_where" else "AND", self.expr(v, q, env, sc)))
        elif k in ("having", "or_having"):
            q.having.append(self.expr(v, q, env, sc))
        elif k == "select":
            q.select = self.select(v, q, env, sc)
        elif k == "select_merge":
            q.select_merge.append(self.select(v, q, env, sc))
        elif k == "order_by":
            q.order.extend(self.order(v, q, env, sc))
        elif k == "group_by":
            items = kids(v) if v.type == "list" else [v]
            q.group.extend(self.expr(x, q, env, sc) for x in items)
        elif k == "limit":
            q.limit = self.value(v, q, env, sc)
        elif k == "offset":
            q.offset = self.value(v, q, env, sc)
        elif k == "distinct":
            if t(v) == "true":
                q.distinct = "DISTINCT"
            elif t(v) not in ("false", "nil"):
                items = kids(v) if v.type == "list" else [v]
                q.distinct = "DISTINCT ON (" + ", ".join(self.order_item(x, q, env, sc)[0] for x in items) + ")"
        elif k == "lock":
            st = string_text(v)
            q.lock = st[0] if st and not st[1] else mark(t(v))
        elif k == "preload":
            q.preload.extend(self.preload_names(v))
        elif k == "update":
            items = pairs(v) if isinstance(v, Node) else list(v.items())
            for kind, kv in items:
                for col, val in (pairs(kv) if isinstance(kv, Node) else []):
                    c = f"{q_ident(self.col(q, 0, col))}"
                    vv = self.value(val, q, env, sc)
                    if kind == "set":
                        q.update.append(f"{c} = {vv}")
                    elif kind == "inc":
                        q.update.append(f"{c} = {q.srcs[0]['alias']}.{c} + {vv}")
                    elif kind == "push":
                        q.update.append(f"{c} = array_append({q.srcs[0]['alias']}.{c}, {vv})")
                    elif kind == "pull":
                        q.update.append(f"{c} = array_remove({q.srcs[0]['alias']}.{c}, {vv})")
        elif k in ("prefix", "hints", "windows", "on", "as"):
            return

    def join(self, q: Q, kind: str, v: Node, env: dict, sc: Scope) -> int | None:
        """Adds a joined source; returns the index of the join clause written, or None."""
        name = ""
        src = v
        if v.type == "binary_operator" and op(v) == "in":
            name, src = t(v.child_by_field_name("left")), v.child_by_field_name("right")
        src = strip(src)
        if src is not None and src.type == "unary_operator" and op(src) == "^":
            src = strip(src.child_by_field_name("operand"))
        if src is not None and src.type == "call" and call_target(src)[1] == "assoc" and call_target(src)[0] in ("", "Ecto", "Ecto.Query"):
            p, _k, _d = call_args(src)
            if len(p) >= 2 and t(p[0]) in env:
                owner = env[t(p[0])]
                idx = self.assoc_join(q, kind, owner, t(p[1]).lstrip(":"))
                if idx is not None:
                    if name:
                        env[name] = len(q.srcs) - 1
                    return idx
            sql = mark(t(src))
            q.runtime += 1
            mod = None
        else:
            got = self.query(src, self.sub(sc)) if src is not None else []
            mod = None
            if got and len(got[0].srcs) == 1 and not got[0].where and not got[0].joins:
                sql, mod = got[0].srcs[0]["sql"], got[0].srcs[0]["mod"]
            elif got:
                sql = "(" + self.select_sql(got[0]) + ")"
            else:
                sql = mark(t(src))
                q.runtime += 1
                q.notes.append(f"a joined source `{trim(t(src), 50)}` is decided at run time")
        i = q.add_src(sql, mod)
        if name:
            env[name] = i
        q.joins.append(f"{kind} {sql} AS {q.srcs[i]['alias']}")
        return len(q.joins) - 1

    def assoc_join(self, q: Q, kind: str, owner: int, assoc: str) -> int | None:
        om = q.srcs[owner]["mod"]
        if om is None or assoc not in om.assocs:
            return None
        a = om.assocs[assoc]
        oal = q.srcs[owner]["alias"]
        if a.through:
            cur, last = owner, None
            for step in a.through:
                last = self.assoc_join(q, kind, cur, step)
                if last is None:
                    return None
                cur = len(q.srcs) - 1
            return last
        tm = self.ix.mods.get(a.target)
        if tm is None or not tm.table:
            return None
        if a.kind == "many_to_many":
            jt = a.join_through
            jmod = None
            if jt.startswith("@mod:"):
                jmod = self.ix.mods.get(jt[5:])
                if jmod is None or not jmod.table:
                    return None
                jt = self.ix.table_of(jmod)
            keys = a.join_keys or [(underscore(om.name) + "_id", "id"), (underscore(tm.name) + "_id", "id")]
            ji = q.add_src(q_table(jt), jmod)
            jal = q.srcs[ji]["alias"]
            q.joins.append(f"{kind} {q_table(jt)} AS {jal} ON {jal}.{q_ident(keys[0][0])} = {oal}.{q_ident(keys[0][1])}")
            ti = q.add_src(q_table(self.ix.table_of(tm)), tm)
            tal = q.srcs[ti]["alias"]
            q.joins.append(f"{kind} {q_table(self.ix.table_of(tm))} AS {tal} ON {tal}.{q_ident(keys[1][1])} = {jal}.{q_ident(keys[1][0])}")
            return len(q.joins) - 1
        ti = q.add_src(q_table(self.ix.table_of(tm)), tm)
        tal = q.srcs[ti]["alias"]
        if a.kind == "belongs_to":
            on = f"{tal}.{q_ident(a.references)} = {oal}.{q_ident(a.fk)}"
        else:
            on = f"{tal}.{q_ident(a.fk)} = {oal}.{q_ident(om.pk[0] if om.pk else 'id')}"
        q.joins.append(f"{kind} {q_table(self.ix.table_of(tm))} AS {tal} ON {on}")
        return len(q.joins) - 1

    def assoc_target(self, assoc: str, owner: Mod | None) -> tuple[Mod, Assoc] | None:
        """The association by name: on the owner's schema when known, else the one schema that defines it (or all that
        define it agree on target and key)."""
        if owner is not None and assoc in owner.assocs:
            return owner, owner.assocs[assoc]
        cands = [(m, a) for m, a in self.ix.assoc_by_name.get(assoc, []) if not a.through]
        if not cands:
            return None
        keys = {(a.kind, a.target, a.fk, a.join_through) for _m, a in cands}
        return cands[0] if len(keys) == 1 else None

    def assoc_query(self, struct: Node, assoc_node: Node, sc: Scope, owner: Mod | None = None, many: bool = False) -> list[Q]:
        name = t(assoc_node).lstrip(":")
        if assoc_node.type == "list" or not re.fullmatch(r"\w+[?!]?", name):
            return []
        found = self.assoc_target(name, owner)
        if found is None:
            return []
        om, a = found
        tm = self.ix.mods.get(a.target)
        if tm is None or not tm.table:
            return []
        q = self.from_mod(tm)
        ids = mark(t(struct)) if not many else mark(t(struct) + " ids")
        cmp = (lambda col, v: f"s0.{q_ident(col)} = ANY({v})") if many else (lambda col, v: f"s0.{q_ident(col)} = {v}")
        if a.kind == "belongs_to":
            q.where.append(("AND", cmp(a.references, ids)))
        elif a.kind == "many_to_many":
            jt = a.join_through
            if jt.startswith("@mod:"):
                jm = self.ix.mods.get(jt[5:])
                if jm is None or not jm.table:
                    return []
                jt = self.ix.table_of(jm)
            keys = a.join_keys or [(underscore(om.name) + "_id", "id"), (underscore(tm.name) + "_id", "id")]
            q.add_src(q_table(jt), None)
            q.joins.append(f"INNER JOIN {q_table(jt)} AS s1 ON s1.{q_ident(keys[1][0])} = s0.{q_ident(keys[1][1])}")
            q.where.append(("AND", cmp(keys[0][0], ids).replace("s0.", "s1.", 1)))
        else:
            q.where.append(("AND", cmp(a.fk, ids)))
        if owner is None:
            q.notes.append(f"association :{name}, found by its name")
        return [q]

    def preload_names(self, v: Node | None) -> list[str]:
        if v is None:
            return []
        if v.type == "atom":
            return [t(v)[1:]]
        out = []
        if v.type == "list":
            for x in kids(v):
                if x.type == "atom":
                    out.append(t(x)[1:])
                elif x.type == "keywords":
                    out.extend(k for k, _ in pairs(x))
        if v.type == "keywords":
            out.extend(k for k, _ in pairs(v))
        return out

    # ---- expressions
    def col(self, q: Q, idx: int, field: str) -> str:
        mod = q.srcs[idx]["mod"] if idx < len(q.srcs) else None
        if mod is not None and field in mod.fields:
            return mod.fields[field][0]
        return field

    def value(self, v: Node | None, q: Q, env: dict, sc: Scope) -> str:
        v = strip(v)
        if v is None:
            return "NULL"
        if v.type == "unary_operator" and op(v) == "^":
            inner = strip(v.child_by_field_name("operand"))
            lit = self.attr_literal(inner, sc)
            return lit if lit is not None else mark(t(inner))
        lit = self.attr_literal(v, sc)
        if lit is not None:
            return lit
        return self.expr(v, q, env, sc)

    def attr_literal(self, v: Node | None, sc: Scope) -> str | None:
        """`@batch_size` bound to a number or string literal in the module."""
        if v is None or v.type != "unary_operator" or op(v) != "@" or sc.m is None:
            return None
        inner = v.child_by_field_name("operand")
        name = call_target(inner)[1] if inner is not None and inner.type == "call" else t(inner)
        val = sc.m.attrs.get(name)
        if val is not None and val.type in ("integer", "float"):
            return t(val).replace("_", "")
        st = string_text(val) if val is not None else None
        if st is not None and not st[1]:
            return "'" + st[0].replace("'", "''") + "'"
        return None

    def expr(self, v: Node | None, q: Q, env: dict, sc: Scope) -> str:
        v = strip(v)
        if v is None:
            return "NULL"
        typ = v.type
        if typ == "unary_operator":
            o = op(v)
            inner = v.child_by_field_name("operand")
            if o == "^":
                return mark(t(inner))
            if o in ("not", "!"):
                if inner is not None and inner.type == "call" and call_target(inner) == ("", "is_nil"):
                    p, _k, _d = call_args(inner)
                    if p:
                        return f"{self.expr(p[0], q, env, sc)} IS NOT NULL"
                return f"NOT ({self.expr(inner, q, env, sc)})"
            if o == "-":
                return "-" + self.expr(inner, q, env, sc)
            return mark(t(v))
        if typ == "binary_operator":
            o = op(v)
            left, right = v.child_by_field_name("left"), v.child_by_field_name("right")
            if o in ("in", "not in"):
                lhs = self.expr(left, q, env, sc)
                r = strip(right)
                neg = o == "not in"
                if r is not None and r.type == "unary_operator" and op(r) == "^":
                    return f"{'NOT (' if neg else ''}{lhs} = ANY({mark(t(r.child_by_field_name('operand')))}){')' if neg else ''}"
                if r is not None and r.type == "list":
                    items = [self.value(x, q, env, sc) for x in kids(r)]
                    return f"{lhs} {'NOT IN' if neg else 'IN'} ({', '.join(items) or 'NULL'})"
                if r is not None and r.type == "call" and call_target(r)[1] == "subquery":
                    p, _k, _d = call_args(r)
                    sub = self.query(p[0], self.sub(sc)) if p else []
                    if sub:
                        return f"{lhs} {'NOT IN' if neg else 'IN'} ({self.select_sql(sub[0])})"
                return f"{lhs} {'NOT IN' if neg else 'IN'} ({mark(t(right))})"
            if o in ("==", "!=") and strip(right) is not None and strip(right).type == "nil":
                return f"{self.expr(left, q, env, sc)} IS {'NOT ' if o == '!=' else ''}NULL"
            if o in BINOP:
                le, re_ = self.expr(left, q, env, sc), self.expr(right, q, env, sc)
                if o in ("and", "or", "&&", "||"):
                    return f"({le}) {BINOP[o]} ({re_})"
                return f"{le} {BINOP[o]} {re_}"
            if o == "<>":
                return f"{self.expr(left, q, env, sc)} || {self.expr(right, q, env, sc)}"
            return mark(t(v))
        if typ == "call":
            mn, fn = call_target(v)
            pos, kw, _d = call_args(v)
            tg = v.child_by_field_name("target")
            if tg is not None and tg.type == "dot" and not pos and not any(c.type == "arguments" for c in v.children):
                pass
            if tg is not None and tg.type == "dot":
                left = tg.child_by_field_name("left")
                right = tg.child_by_field_name("right")
                if left is not None and left.type == "identifier" and t(left) in env and right is not None:
                    i = env[t(left)]
                    return f"{q.srcs[i]['alias']}.{q_ident(self.col(q, i, t(right)))}"
                if left is not None and left.type == "identifier" and t(left) not in env:
                    return mark(t(v))
            if mn == "":
                if fn == "is_nil" and pos:
                    return f"{self.expr(pos[0], q, env, sc)} IS NULL"
                if fn == "field" and len(pos) == 2 and t(pos[0]) in env:
                    i = env[t(pos[0])]
                    f_ = pos[1]
                    if f_.type == "atom":
                        return f"{q.srcs[i]['alias']}.{q_ident(self.col(q, i, t(f_)[1:]))}"
                    return f"{q.srcs[i]['alias']}.{mark(t(f_))}"
                if fn == "fragment" and pos:
                    st = string_text(pos[0])
                    if st is None:
                        return mark(t(v))
                    parts = st[0].split("?")
                    if len(parts) - 1 != len(pos) - 1:
                        return mark(t(v))
                    out = parts[0]
                    for a, rest in zip(pos[1:], parts[1:]):
                        out += self.value(a, q, env, sc) + rest
                    return "(" + out + ")"
                if fn in ("like", "ilike") and len(pos) == 2:
                    return f"{self.expr(pos[0], q, env, sc)} {fn.upper()} {self.value(pos[1], q, env, sc)}"
                if fn == "count":
                    if not pos:
                        return "count(*)"
                    inner = self.expr(pos[0], q, env, sc) if pos[0].type != "identifier" or t(pos[0]) not in env else "*"
                    if len(pos) > 1 and t(pos[1]) == ":distinct":
                        return f"count(DISTINCT {inner})"
                    return f"count({inner})"
                if fn in AGG and pos:
                    return f"{AGG[fn]}({', '.join(self.expr(p, q, env, sc) for p in pos)})"
                if fn in ("type", "selected_as") and pos:
                    inner = self.value(pos[0], q, env, sc)
                    if fn == "selected_as" and len(pos) > 1:
                        return f"{inner} AS {q_ident(t(pos[1]).lstrip(':'))}"
                    return inner
                if fn == "exists" and pos:
                    sub = self.query(pos[0], self.sub(sc))
                    if sub:
                        return f"EXISTS ({self.select_sql(sub[0])})"
                if fn in ("ago", "from_now", "datetime_add", "date_add") and pos:
                    return mark(t(v))
            return mark(t(v))
        if typ == "identifier":
            nm = t(v)
            if nm in env:
                i = env[nm]
                return f"{q.srcs[i]['alias']}.*"
            return mark(nm)
        if typ in ("string", "sigil"):
            st = string_text(v)
            if st is not None and not st[1]:
                return "'" + st[0].replace("'", "''") + "'"
            return mark(t(v))
        if typ in ("integer", "float"):
            return t(v).replace("_", "")
        if typ == "boolean":
            return t(v).upper()
        if typ == "nil":
            return "NULL"
        if typ == "atom":
            return "'" + t(v)[1:] + "'"
        if typ == "list":
            return "ARRAY[" + ", ".join(self.value(x, q, env, sc) for x in kids(v)) + "]"
        return mark(t(v))

    def all_cols(self, q: Q, i: int) -> list[str]:
        mod = q.srcs[i]["mod"]
        al = q.srcs[i]["alias"]
        if mod is not None and mod.fields:
            return [f"{al}.{q_ident(c)}" for c in mod.columns()]
        return [f"{al}.*"]

    def select(self, v: Node, q: Q, env: dict, sc: Scope) -> str:
        v = strip(v)
        if v is None:
            return "*"
        items: list[str] = []
        if v.type == "identifier" and t(v) in env:
            items = self.all_cols(q, env[t(v)])
        elif v.type == "map":
            for c in kids(v):
                if c.type == "map_content":
                    for x in kids(c):
                        if x.type == "keywords":
                            items.extend(self.select(val, q, env, sc) for _k, val in pairs(x))
                        elif x.type == "binary_operator" and op(x) == "=>":
                            items.append(self.select(x.child_by_field_name("right"), q, env, sc))
                        elif x.type == "binary_operator" and op(x) == "|":
                            items.append(self.select(x.child_by_field_name("left"), q, env, sc))
                            for kk in kids(x.child_by_field_name("right")):
                                if kk.type == "keywords":
                                    items.extend(self.select(val, q, env, sc) for _k, val in pairs(kk))
                elif c.type == "struct":
                    continue
        elif v.type in ("tuple", "list"):
            for x in kids(v):
                if x.type == "keywords":
                    items.extend(self.select(val, q, env, sc) for _k, val in pairs(x))
                else:
                    items.append(self.select(x, q, env, sc))
        elif v.type == "call" and call_target(v) in (("", "struct"), ("", "map")):
            p, _k, _d = call_args(v)
            if len(p) == 2 and t(p[0]) in env:
                i = env[t(p[0])]
                fields = self.ix.atom_list(sc.m, p[1]) if sc.m is not None else None
                if fields:
                    items = [f"{q.srcs[i]['alias']}.{q_ident(self.col(q, i, f_))}" for f_ in fields]
                else:
                    items = self.all_cols(q, i)
        elif v.type == "call" and call_target(v) == ("", "merge"):
            p, _k, _d = call_args(v)
            items = [self.select(x, q, env, sc) for x in p]
        else:
            items = [self.expr(v, q, env, sc)]
        return ", ".join(x for x in items if x) or "*"

    def order_item(self, x: Node, q: Q, env: dict, sc: Scope, direction: str = "") -> tuple[str, str]:
        return self.expr(x, q, env, sc), direction

    def order(self, v: Node, q: Q, env: dict, sc: Scope) -> list[str]:
        v = strip(v)
        out = []
        dirs = {"asc": "", "desc": " DESC", "asc_nulls_first": " NULLS FIRST", "asc_nulls_last": " NULLS LAST",
                "desc_nulls_first": " DESC NULLS FIRST", "desc_nulls_last": " DESC NULLS LAST"}
        if v.type == "unary_operator" and op(v) == "^":
            q.runtime += 1
            return [mark(t(v.child_by_field_name("operand")))]
        items = kids(v) if v.type == "list" else [v]
        for x in items:
            if x.type == "keywords":
                for k, val in pairs(x):
                    targets = kids(val) if val.type == "list" else [val]
                    for tv in targets:
                        col = f"{q.srcs[0]['alias']}.{q_ident(self.col(q, 0, t(tv)[1:]))}" if tv.type == "atom" else self.expr(tv, q, env, sc)
                        out.append(col + dirs.get(k, ""))
            elif x.type == "tuple" and len(kids(x)) == 2:
                out.append(self.expr(kids(x)[1], q, env, sc) + dirs.get(t(kids(x)[0]).lstrip(":"), ""))
            elif x.type == "atom":
                out.append(f"{q.srcs[0]['alias']}.{q_ident(self.col(q, 0, t(x)[1:]))}")
            else:
                out.append(self.expr(x, q, env, sc))
        return out

    # ---- SQL
    def _where(self, q: Q) -> str:
        acc = ""
        for conj, cond in q.where:
            if not acc:
                acc = f"({cond})"
            elif conj == "OR":
                acc = f"({acc} OR ({cond}))"
            else:
                acc = f"{acc} AND ({cond})"
        return acc

    def from_clause(self, q: Q) -> str:
        s = q.srcs[0]
        out = f" FROM {s['sql']} AS {s['alias']}"
        for j in q.joins:
            out += " " + j
        return out

    def select_sql(self, q: Q, select: str | None = None) -> str:
        cols = select or q.select or ", ".join(self.all_cols(q, 0))
        if q.select_merge:
            cols = ", ".join([cols] + q.select_merge)
        sql = "SELECT " + (q.distinct + " " if q.distinct else "") + cols + self.from_clause(q)
        w = self._where(q)
        if w:
            sql += " WHERE " + w
        if q.group:
            sql += " GROUP BY " + ", ".join(q.group)
        if q.having:
            sql += " HAVING " + " AND ".join(f"({h})" for h in q.having)
        if q.order:
            sql += " ORDER BY " + ", ".join(q.order)
        if q.limit:
            sql += " LIMIT " + q.limit
        if q.offset:
            sql += " OFFSET " + q.offset
        if q.lock:
            sql += " " + q.lock
        return sql

    def scoped(self, q: Q) -> str:
        """`WHERE` for an update / delete of the query's rows; joins become `pk IN (SELECT ...)`."""
        s = q.srcs[0]
        if q.joins:
            pk = (s["mod"].pk if s["mod"] is not None else []) or ["id"]
            inner = Q()
            inner.__dict__.update(q.copy().__dict__)
            inner.select, inner.order, inner.limit, inner.offset, inner.select_merge = f"{s['alias']}.{q_ident(pk[0])}", [], None, None, []
            return f" WHERE {s['alias']}.{q_ident(pk[0])} IN ({self.select_sql(inner)})"
        w = self._where(q)
        return " WHERE " + w if w else ""


# ---------------------------------------------------------------------------------------------- call sites
class Run:
    def __init__(self, ix: Index, files: list):
        self.ix, self.files = ix, files
        self.e = Ecto(ix)
        self.out: list[RawSite] = []

    def repo_of(self, m: Mod | None, name: str) -> tuple[bool, str]:
        """(is an Ecto repo, engine)."""
        full = self.ix.resolve(m, name)
        rm = self.ix.mods.get(full)
        if rm is not None:
            return (rm.repo_engine is not None, rm.repo_engine or "")
        if name.split(".")[-1].endswith("Repo"):
            repos = [x for x in self.ix.mods.values() if x.repo_engine is not None and x.name.split(".")[-1] == name.split(".")[-1]]
            if len(repos) == 1:
                return True, repos[0].repo_engine or ""
            return True, ""
        return False, ""

    def _scan_file(self, f) -> None:
        # enclosing module and function of each node, by byte ranges
        mods = sorted((m for m in self.ix.mods.values() if m.f is f), key=lambda m: m.node.start_byte)
        for n in walk(f.root):
            if n.type != "call":
                continue
            mn, fn = call_target(n)
            if not mn or fn not in REPO_FUNCS:
                continue
            if not (mn.split(".")[-1].endswith("Repo")):
                continue
            m = None
            for x in mods:
                if x.node.start_byte <= n.start_byte < x.node.end_byte:
                    m = x
            is_repo, engine = self.repo_of(m, mn)
            if not is_repo:
                continue
            clause = self.enclosing_def(n)
            sc = Scope(f, m, clause, {}, 0, ())
            try:
                self.site(f, m, n, mn, fn, engine, sc)
            except RecursionError:
                self.miss(f, n, "expression too deep", f.test)

    @staticmethod
    def enclosing_def(n: Node) -> Node | None:
        p = n.parent
        while p is not None:
            if p.type == "call" and call_target(p)[0] == "" and call_target(p)[1] in ("def", "defp", "defmacro", "defmacrop"):
                return p
            p = p.parent
        return None

    def symbol(self, m: Mod | None, clause: Node | None) -> str:
        name = ""
        if clause is not None:
            pos, _k, _d = call_args(clause)
            head = pos[0] if pos else None
            if head is not None and head.type == "binary_operator" and op(head) == "when":
                head = head.child_by_field_name("left")
            name = t(head) if head is not None and head.type == "identifier" else call_target(head)[1] if head is not None and head.type == "call" else ""
        return ".".join(x for x in ((m.name if m else ""), name) if x)

    @staticmethod
    def in_loop(n: Node) -> bool:
        p = n.parent
        while p is not None:
            if p.type == "call":
                mn, fn = call_target(p)
                if mn == "" and fn in ("def", "defp"):
                    return False
                if (mn == "" and fn == "for") or LOOP_FUNCS.match(f"{mn}.{fn}"):
                    if p.child_by_field_name("target") is not None and not (p.child_by_field_name("target").start_byte <= n.start_byte < p.child_by_field_name("target").end_byte):
                        return True
            p = p.parent
        return False

    def miss(self, f, n: Node, reason: str, test: bool) -> None:
        STATS.miss(LIB, reason, f.rel, n.start_point[0] + 1, test)

    def emit(self, f, m, n: Node, start: Node, sink: str, sql: str | None, resolution: str, table: str, operation: str,
             engine: str, sc: Scope, notes: list[str], confidence: str, mechanism: str, expr: Node | None = None) -> None:
        orm = {"library": LIB, "model_or_table": table, "operation": operation, "confidence": confidence,
               "mechanism": mechanism if not self.in_loop(n) or mechanism != "orm_api" else "orm_api_in_loop"}
        if notes:
            orm["notes"] = "; ".join(dict.fromkeys(notes))
        self.out.append(RawSite(
            file=f.rel, line=start.start_point[0] + 1, end_line=n.end_point[0] + 1, language="elixir", kind="call",
            sink=sink, symbol=self.symbol(m, sc.fn), sql=sql, resolution=resolution,
            expr=trim(t(expr if expr is not None else n)), in_loop=self.in_loop(n), engine_hint=engine, is_test=f.test,
            known_sink=True, orm=orm))

    def site(self, f, m: Mod | None, n: Node, mn: str, fn: str, engine: str, sc: Scope) -> None:
        pos, kw, _d = call_args(n)
        parent = n.parent
        piped_node = None
        if parent is not None and parent.type == "binary_operator" and op(parent) == "|>" and parent.child_by_field_name("right") is not None \
                and parent.child_by_field_name("right").id == n.id:
            piped_node = parent.child_by_field_name("left")
        args = ([piped_node] if piped_node is not None else []) + pos
        start = piped_node if piped_node is not None else n
        sink = f"{mn}.{fn}"
        test = f.test
        STATS.seen(LIB, test)
        e = self.e
        base = fn.rstrip("!")
        if base in ("query",):
            sql_node = args[0] if args else None
            text, res = self.raw_sql(sql_node, sc)
            if text is None:
                self.emit(f, m, n, start, sink, None, "unresolved", "", "raw", engine, sc,
                          ["raw SQL held where this reader cannot follow it"], "low", "orm_raw_fragment", sql_node)
                self.miss(f, n, "raw SQL text not found", test)
                return
            self.emit(f, m, n, start, sink, text, res, "", "raw", engine, sc, [], "high", "orm_raw_fragment", sql_node)
            STATS.hit(LIB, 1, test)
            return
        if not args:
            self.miss(f, n, "no query argument", test)
            return
        first = args[0]
        notes: list[str] = []
        if base in ("all", "one", "stream", "exists?", "aggregate", "delete_all", "update_all", "get", "get_by", "reload"):
            if base == "reload":
                qs = self.struct_query(first, sc)
            else:
                qs = e.query(first, sc)
            if not qs:
                self.unknown(f, m, n, start, sink, engine, sc, first, base, "the query's source is not known here")
                return
            sqls = []
            for q in qs:
                q = q.copy()
                op_name = "select"
                if base in ("get",) and len(args) > 1:
                    pk = (q.root_mod.pk if q.root_mod else []) or ["id"]
                    q.where.append(("AND", f"s0.{q_ident(pk[0])} = {e.value(args[1], q, {}, sc)}"))
                elif base == "get_by" and len(args) > 1:
                    kv = pairs(args[1]) if args[1].type in ("list", "keywords") else []
                    if not kv and args[1].type == "map":
                        kv = [(k, v) for c in kids(args[1]) if c.type == "map_content" for x in kids(c) if x.type == "keywords" for k, v in pairs(x)]
                    if kv:
                        q.where.append(("AND", " AND ".join(f"s0.{q_ident(e.col(q, 0, k))} = {e.value(v, q, {}, sc)}" for k, v in kv)))
                    else:
                        q.where.append(("AND", mark(t(args[1]))))
                        q.runtime += 1
                if base == "get_by" and kw and len(args) == 1:
                    q.where.append(("AND", " AND ".join(f"s0.{q_ident(e.col(q, 0, k))} = {e.value(v, q, {}, sc)}" for k, v in kw.items())))
                if base == "exists?":
                    sql = "SELECT TRUE" + e.from_clause(q) + (" WHERE " + e._where(q) if q.where else "") + " LIMIT 1"
                elif base == "aggregate":
                    agg = t(args[1]).lstrip(":") if len(args) > 1 else "count"
                    field = t(args[2]).lstrip(":") if len(args) > 2 else ""
                    target = f"s0.{q_ident(e.col(q, 0, field))}" if field else "*"
                    agg_sql = f"{agg}({target})"
                    if q.limit or q.offset or q.distinct or q.group:
                        sql = f"SELECT {agg}(*) FROM (" + e.select_sql(q) + ") AS s"
                    else:
                        q.order = []
                        sql = e.select_sql(q, select=agg_sql)
                    op_name = "count" if agg == "count" else "aggregate"
                elif base == "delete_all":
                    s0 = q.srcs[0]
                    sql = f"DELETE FROM {s0['sql']} AS {s0['alias']}" + e.scoped(q)
                    op_name = "delete"
                elif base == "update_all":
                    upd = args[1] if len(args) > 1 else None
                    if upd is not None:
                        e.clause(q, "update", upd, {}, sc)
                    elif kw:
                        e.clause(q, "update", kw, {}, sc)
                    s0 = q.srcs[0]
                    if not q.update:
                        q.update.append(mark(t(upd) if upd is not None else "updates") + " = " + mark("values"))
                        q.runtime += 1
                    sql = f"UPDATE {s0['sql']} AS {s0['alias']} SET " + ", ".join(q.update) + e.scoped(q)
                    op_name = "update"
                else:
                    sql = e.select_sql(q)
                sqls.append((sql, q, op_name))
                for pl in q.preload if base in ("all", "one", "get", "get_by") else []:
                    pq = self.preload_query(pl, q.root_mod)
                    if pq is not None:
                        sqls.append((e.select_sql(pq), pq, "select"))
            self.emit_all(f, m, n, start, sink, engine, sc, sqls, first)
            return
        if base == "preload":
            names = e.preload_names(args[1]) if len(args) > 1 else []
            owner = self.struct_mod(first, sc)
            sqls = []
            for nm in names:
                pq = self.preload_query(nm, owner)
                if pq is not None:
                    sqls.append((e.select_sql(pq), pq, "select"))
            if not sqls:
                self.unknown(f, m, n, start, sink, engine, sc, args[1] if len(args) > 1 else first, "select",
                             "the association's schema is not known here")
                return
            self.emit_all(f, m, n, start, sink, engine, sc, sqls, args[1] if len(args) > 1 else first)
            return
        if base in ("insert", "update", "delete", "insert_or_update"):
            mod = self.struct_mod(first, sc)
            if mod is None or not mod.table:
                self.unknown(f, m, n, start, sink, engine, sc, first, base, "the struct's schema is not known here")
                return
            table = q_table(self.ix.table_of(mod))
            pk = mod.pk or ["id"]
            fields, how = self.changed_fields(first, mod, sc)
            notes = [] if how == "exact" else [how]
            conf = "high" if how == "exact" else "medium"
            if base == "delete":
                sql = f"DELETE FROM {table} WHERE {q_ident(pk[0])} = {mark(t(first) + '.' + pk[0])}"
                op_name = "delete"
            elif base == "insert" or base == "insert_or_update":
                cols = [c for c in fields if c not in mod.pk or c in self.literal_keys(first)]
                for ts in ("inserted_at", "updated_at"):
                    if ts in mod.fields and ts not in cols:
                        cols.append(ts)
                cols_sql = [mod.fields[c][0] if c in mod.fields else c for c in cols]
                sql = f"INSERT INTO {table} ({', '.join(q_ident(c) for c in cols_sql)}) VALUES ({', '.join(mark(c) for c in cols)})"
                if mod.pk:
                    sql += f" RETURNING {q_ident(mod.pk[0])}"
                op_name = "insert"
                oc = kw.get("on_conflict")
                if oc is not None:
                    if t(oc) == ":nothing":
                        sql = sql.replace(" RETURNING", " ON CONFLICT DO NOTHING RETURNING") if " RETURNING" in sql else sql + " ON CONFLICT DO NOTHING"
                    else:
                        notes.append(f"on_conflict: {trim(t(oc), 60)}")
                if base == "insert_or_update":
                    notes.append("insert_or_update: an UPDATE when the struct is already loaded")
            else:
                cols = [c for c in fields if c not in mod.pk]
                if "updated_at" in mod.fields and "updated_at" not in cols:
                    cols.append("updated_at")
                if not cols:
                    cols = [c for c in mod.fields if c not in mod.pk]
                sets = ", ".join(f"{q_ident(mod.fields[c][0] if c in mod.fields else c)} = {mark(c)}" for c in cols)
                sql = f"UPDATE {table} SET {sets} WHERE {q_ident(pk[0])} = {mark(pk[0])}"
                op_name = "update"
            self.emit(f, m, n, start, sink, sql, "orm", self.ix.table_of(mod), op_name, engine, sc, notes, conf, "orm_api", first)
            STATS.hit(LIB, 1, test)
            return
        if base == "insert_all":
            src = args[0]
            qs = e.query(src, sc)
            if not qs:
                self.unknown(f, m, n, start, sink, engine, sc, src, "insert", "the target table is not known here")
                return
            q = qs[0]
            mod = q.root_mod
            rows = args[1] if len(args) > 1 else None
            cols = self.row_keys(rows, sc)
            conf, notes = "high", []
            if cols is None:
                cols = [c for c in (mod.fields if mod else {}) if c not in (mod.pk if mod else [])]
                notes.append("the rows' keys are decided at run time: the schema's fields are listed")
                conf = "medium"
                if not cols:
                    self.unknown(f, m, n, start, sink, engine, sc, src, "insert", "the rows' columns are not known here")
                    return
            cols_sql = [e.col(q, 0, c) for c in cols]
            sql = f"INSERT INTO {q.srcs[0]['sql']} ({', '.join(q_ident(c) for c in cols_sql)}) VALUES ({', '.join(mark(c) for c in cols)})"
            oc = kw.get("on_conflict")
            if oc is not None:
                if t(oc) == ":nothing":
                    sql += " ON CONFLICT DO NOTHING"
                else:
                    notes.append(f"on_conflict: {trim(t(oc), 60)}")
            notes.append("one VALUES row stands for every row inserted")
            self.emit(f, m, n, start, sink, sql, "orm", self.ix.table_of(mod) if mod else q.srcs[0]["sql"].strip('"'), "insert",
                      engine, sc, notes, conf, "orm_api", rows)
            STATS.hit(LIB, 1, test)
            return
        self.miss(f, n, f"Repo.{fn} not translated", test)

    def emit_all(self, f, m, n, start, sink, engine, sc, sqls, expr) -> None:
        seen = set()
        cap = SETTINGS["max_variants"]
        k = 0
        for sql, q, op_name in sqls:
            if sql in seen:
                continue
            seen.add(sql)
            k += 1
            if k > cap * 2:
                break
            notes = list(q.notes)
            if q.followed:
                notes.append("query built in " + ", ".join(dict.fromkeys(q.followed)))
            conf = "high"
            if q.runtime or "«" in re.sub(r"(?:=|ANY\(|IN \(|LIMIT|OFFSET|VALUES \(|, |<>|>=|<=|>|<|LIKE|ILIKE)\s*«[^»]*»", "", sql):
                conf = "medium"
            if len(sqls) > 1:
                notes.append(f"{min(len(sqls), cap * 2)} statements for this call")
            mod = q.root_mod
            table = self.ix.table_of(mod) if mod is not None else q.srcs[0]["sql"].strip('"')
            self.emit(f, m, n, start, sink, sql, "orm", table, op_name, engine, sc, notes, conf, "orm_api", expr)
        STATS.hit(LIB, min(k, cap * 2), f.test)

    def unknown(self, f, m, n, start, sink, engine, sc, node, operation, reason) -> None:
        self.emit(f, m, n, start, sink, None, "unresolved", "", operation, engine, sc, [reason], "low", "orm_api", node)
        self.miss(f, n, reason, f.test)

    def preload_query(self, name: str, owner: Mod | None) -> Q | None:
        e = self.e
        found = e.assoc_target(name, owner)
        if found is None:
            return None
        om, a = found
        tm = self.ix.mods.get(a.target)
        if tm is None or not tm.table:
            return None
        q = e.from_mod(tm)
        ids = mark(f"ids of the loaded {om.name.split('.')[-1]} rows")
        if a.kind == "belongs_to":
            q.where.append(("AND", f"s0.{q_ident(a.references)} = ANY({ids})"))
        elif a.kind == "many_to_many":
            jt = a.join_through
            if jt.startswith("@mod:"):
                jm = self.ix.mods.get(jt[5:])
                if jm is None or not jm.table:
                    return None
                jt = self.ix.table_of(jm)
            keys = a.join_keys or [(underscore(om.name) + "_id", "id"), (underscore(tm.name) + "_id", "id")]
            q.add_src(q_table(jt), None)
            q.joins.append(f"INNER JOIN {q_table(jt)} AS s1 ON s0.{q_ident(keys[1][1])} = s1.{q_ident(keys[1][0])}")
            q.where.append(("AND", f"s1.{q_ident(keys[0][0])} = ANY({ids})"))
        else:
            q.where.append(("AND", f"s0.{q_ident(a.fk)} = ANY({ids})"))
        q.notes.append(f"preload of :{name}" + ("" if owner is not None else ", association found by its name"))
        return q

    def struct_query(self, node: Node, sc: Scope) -> list[Q]:
        mod = self.struct_mod(node, sc)
        if mod is None or not mod.table:
            return []
        q = self.e.from_mod(mod)
        pk = mod.pk or ["id"]
        q.where.append(("AND", f"s0.{q_ident(pk[0])} = {mark(t(node) + '.' + pk[0])}"))
        return [q]

    def struct_mod(self, node: Node | None, sc: Scope, depth: int = 0) -> Mod | None:
        """The schema of a struct or changeset expression: `%Site{}`, `Site.changeset(...)`, a pipe that starts with
        one, a variable assigned one of those, a `Repo.get(Site, ...)` result."""
        node = strip(node)
        if node is None or depth > 6:
            return None
        if node.type == "map":
            for c in kids(node):
                if c.type == "struct":
                    m = self.ix.mod(sc.m, t(c).lstrip("%"))
                    if m is not None and m.table:
                        return m
            return None
        if node.type == "binary_operator" and op(node) == "|>":
            right = node.child_by_field_name("right")
            if right is not None and right.type == "call":
                mn, fn = call_target(right)
                if mn:
                    m = self.ix.mod(sc.m, mn)
                    if m is not None and m.table:
                        return m
                elif fn in ("changeset",) and sc.m is not None and sc.m.table:
                    return sc.m
            return self.struct_mod(node.child_by_field_name("left"), sc, depth + 1)
        if node.type == "call":
            mn, fn = call_target(node)
            pos, _k, _d = call_args(node)
            if mn and not mn.endswith("Repo"):
                m = self.ix.mod(sc.m, mn)
                if m is not None and m.table:
                    return m
                if mn in ("Ecto.Changeset", "Changeset") and pos:
                    return self.struct_mod(pos[0], sc, depth + 1)
            elif mn.endswith("Repo") and fn.rstrip("!") in ("get", "get_by", "one", "insert", "update", "reload") and pos:
                qs = self.e.query(pos[0], sc)
                if qs and qs[0].root_mod is not None:
                    return qs[0].root_mod
                return self.struct_mod(pos[0], sc, depth + 1)
            elif mn == "":
                if fn in ("change", "cast", "put_change", "put_assoc", "change_struct", "force_change") and pos:
                    return self.struct_mod(pos[0], sc, depth + 1)
                if sc.m is not None and sc.m.table and fn in sc.m.fns and "changeset" in fn:
                    return sc.m
            return None
        if node.type == "identifier":
            rhs = self.e.assignment(node, t(node), sc)
            if rhs is not None:
                return self.struct_mod(rhs, sc, depth + 1)
            # a parameter named after a schema: `def update_site(site, attrs)` -> Site, when that name is unique
            nm = t(node)
            cands = [m for m in self.ix.mods.values() if m.table and underscore(m.name) == nm]
            if len(cands) == 1:
                return cands[0]
        return None

    def literal_keys(self, node: Node | None) -> list[str]:
        node = strip(node)
        if node is None or node.type != "map":
            return []
        out = []
        for c in kids(node):
            if c.type == "map_content":
                for x in kids(c):
                    if x.type == "keywords":
                        out.extend(k for k, _ in pairs(x))
        return out

    def changed_fields(self, node: Node | None, mod: Mod, sc: Scope) -> tuple[list[str], str]:
        """The fields an insert / update writes: the struct literal's keys, the keywords of `change(...)`, the
        fields `cast` takes in the changeset function called. With none of those, every field (said so)."""
        found: list[str] = []
        exact = True
        stack = [strip(node)]
        seen = 0
        while stack and seen < 50:
            n = stack.pop()
            seen += 1
            if n is None:
                continue
            if n.type == "map":
                found.extend(self.literal_keys(n))
                continue
            if n.type == "binary_operator" and op(n) == "|>":
                stack.append(n.child_by_field_name("left"))
                stack.append(n.child_by_field_name("right"))
                continue
            if n.type == "call":
                mn, fn = call_target(n)
                pos, kw, _d = call_args(n)
                if fn in ("change", "put_change", "force_change", "change_struct"):
                    found.extend(kw.keys())
                    if fn in ("put_change", "force_change") and len(pos) >= 2 and pos[-2].type == "atom":
                        found.append(t(pos[-2])[1:])
                    for p in pos[:1]:
                        stack.append(p)
                    continue
                target = self.ix.mod(sc.m, mn) if mn else sc.m
                if target is not None and fn in target.casts:
                    found.extend(target.casts[fn])
                    for p in pos[:1]:
                        stack.append(p)
                    continue
                if target is not None and fn in target.fns:
                    exact = False
                for p in pos[:1]:
                    stack.append(p)
                continue
            if n.type == "identifier":
                rhs = self.e.assignment(n, t(n), sc)
                if rhs is not None:
                    stack.append(rhs)
        fields = [x for x in dict.fromkeys(found) if x in mod.fields or x + "_id" in mod.fields]
        fields = [x if x in mod.fields else x + "_id" for x in fields]
        if not fields:
            return [c for c in mod.fields if c not in mod.pk], "the fields written are decided at run time: every field of the schema is listed"
        return fields, "exact" if exact else "fields from the changeset functions read; a helper may change more"

    def row_keys(self, rows: Node | None, sc: Scope) -> list[str] | None:
        rows = strip(rows)
        if rows is None:
            return None
        if rows.type == "identifier":
            rhs = self.e.assignment(rows, t(rows), sc)
            return self.row_keys(rhs, sc) if rhs is not None else None
        if rows.type == "list" and kids(rows):
            first = kids(rows)[0]
            if first.type == "map":
                keys = self.literal_keys(first)
                return keys or None
            if first.type == "list" or first.type == "keywords":
                keys = [k for k, _ in pairs(first)]
                return keys or None
        # Enum.map(xs, fn x -> %{a: ..} end) / for x <- xs, do: %{...}
        for n in walk(rows):
            if n.type == "map" and n.start_byte > rows.start_byte:
                keys = self.literal_keys(n)
                if keys:
                    return keys
        return None

    def raw_sql(self, node: Node | None, sc: Scope, depth: int = 0) -> tuple[str | None, str]:
        node = strip(node)
        if node is None or depth > 4:
            return None, ""
        st = string_text(node)
        if st is not None:
            return st[0], ("template" if st[1] else "literal")
        if node.type == "identifier":
            rhs = self.e.assignment(node, t(node), sc)
            if rhs is not None:
                txt, res = self.raw_sql(rhs, sc, depth + 1)
                return txt, ("constant" if res == "literal" else res)
        if node.type == "unary_operator" and op(node) == "@" and sc.m is not None:
            inner = node.child_by_field_name("operand")
            name = call_target(inner)[1] if inner is not None and inner.type == "call" else t(inner)
            val = sc.m.attrs.get(name)
            if val is not None:
                txt, res = self.raw_sql(val, sc, depth + 1)
                return txt, ("constant" if res == "literal" else res)
        if node.type == "binary_operator" and op(node) == "<>":
            a, ra = self.raw_sql(node.child_by_field_name("left"), sc, depth + 1)
            b, rb = self.raw_sql(node.child_by_field_name("right"), sc, depth + 1)
            if a is not None and b is not None:
                return a + b, ("template" if "template" in (ra, rb) else "constant")
        return None, ""


# ---------------------------------------------------------------------------------------------- tables
MIGRATION_DIR = re.compile(r"(^|/)priv/[^/]*repo[^/]*/migrations/|(^|/)migrations/")


def _down_spans(root: Node) -> list[tuple[int, int]]:
    """Byte spans of the `def down` clauses of a migration: what they create or drop undoes the migration."""
    out = []
    for n in walk(root):
        if n.type == "call" and call_target(n) == ("", "def"):
            pos, _kw, _do = call_args(n)
            head = pos[0] if pos else None
            name = call_target(head)[1] if head is not None and head.type == "call" else t(head)
            if name == "down":
                out.append((n.start_byte, n.end_byte))
    return out


def _index_entry(tbl_name: str, call: Node, rel: str) -> dict | None:
    """{name, columns, unique, where?, partial?, method?, include?, expr?, at} of `index(:t, [:a, :b], ...)` /
    `unique_index(...)`, or None. A column written as an expression keeps its text in `expr` and no columns."""
    fn = call_target(call)[1]
    tp, tkw, _ = call_args(call)
    if len(tp) < 2:
        return None
    items = kids(tp[1]) if tp[1].type == "list" else [tp[1]]
    cols, exprs = [], []
    for x in items:
        st = string_text(x)
        name = t(x)[1:] if x.type == "atom" else (st[0] if st and not st[1] else "")
        (cols if re.fullmatch(r"\w+", name or "") else exprs).append(name or t(x))
    if not cols and not exprs:
        return None
    nm = tkw.get("name")
    name = (t(nm)[1:] if nm is not None and nm.type == "atom" else (string_text(nm) or ("",))[0]) if nm is not None else ""
    entry = {"name": name or f"{tbl_name.rsplit('.', 1)[-1]}_{'_'.join(cols + ['expr'] * bool(exprs))}_index",
             "columns": [] if exprs else cols, "unique": fn == "unique_index" or t(tkw.get("unique")) == "true",
             "at": f"{rel}:{call.start_point[0] + 1}"}
    if exprs:
        entry["expr"] = ", ".join(exprs)
    where = string_text(tkw.get("where")) if "where" in tkw else None
    if "where" in tkw:
        entry["partial"] = True
        if where and not where[1]:
            entry["where"] = where[0]
    if "using" in tkw:
        entry["method"] = t(tkw["using"]).lstrip(":").strip('"')
    if "include" in tkw:
        entry["include"] = [t(x)[1:] for x in kids(tkw["include"]) if x.type == "atom"]
    return entry


def migration_tables(files: list, schema_tables: dict[str, Table]) -> dict[str, Table]:
    out: dict[str, Table] = {}
    for f in sorted(files, key=lambda f: f.rel):
        if not MIGRATION_DIR.search(f.rel) or (b"table(" not in f.src and b"index(" not in f.src):
            continue
        down = _down_spans(f.root)
        for n in walk(f.root):
            if n.type != "call":
                continue
            mn, fn = call_target(n)
            if mn or fn not in ("create", "create_if_not_exists", "alter", "drop", "drop_if_exists"):
                continue
            pos, _kw, do = call_args(n)
            if pos and pos[0].type == "call" and call_target(pos[0])[1] in ("index", "unique_index"):
                # `create index(:t, [:c])`, `create unique_index(...)`, `drop index(...)`: the indexes the sandbox builds too
                if any(a <= n.start_byte < b for a, b in down):
                    continue
                ip, ikw, _ = call_args(pos[0])
                if not ip:
                    continue
                iname = t(ip[0]).lstrip(":").strip('"')
                if not re.fullmatch(r"\w+", iname):
                    continue
                prefix = string_text(ikw["prefix"])[0] if "prefix" in ikw and string_text(ikw["prefix"]) else ""
                full = (prefix + "." if prefix else "") + iname
                entry = _index_entry(full, pos[0], f.rel)
                if entry is None:
                    continue
                tbl = out.setdefault(full, Table(name=full, defined_at=[]))
                same = [i for i in tbl.indexes if i["name"] == entry["name"] or (i["columns"] and i["columns"] == entry["columns"]
                                                                                 and i.get("where") == entry.get("where"))]
                if fn.startswith("drop"):
                    tbl.indexes = [i for i in tbl.indexes if i not in same]
                elif not same:
                    tbl.indexes.append(entry)
                continue
            if fn.startswith("drop") or not pos or pos[0].type != "call" or call_target(pos[0])[1] != "table":
                continue
            tp, tkw, _ = call_args(pos[0])
            if not tp:
                continue
            name = t(tp[0]).lstrip(":").strip('"')
            if not re.fullmatch(r"\w+", name):
                continue
            prefix = string_text(tkw["prefix"])[0] if "prefix" in tkw and string_text(tkw["prefix"]) else ""
            full = (prefix + "." if prefix else "") + name
            tbl = out.get(full)
            if tbl is None or (not tbl.columns and fn != "alter"):     # an index seen first (its table made by raw SQL)
                tbl = tbl or Table(name=full, defined_at=[])
                out[full] = tbl
                if fn != "alter" and t(tkw.get("primary_key")) != "false":
                    # the key Ecto adds: `id bigserial`, or `primary_key: [name: :uuid, type: :binary_id]` (a uuid Ecto
                    # generates on insert, so a statement read from the code leaves it to the database here)
                    pkn, pkt = "id", "bigserial"
                    pko = tkw.get("primary_key")
                    if pko is not None and pko.type in ("list", "keywords"):
                        found = re.findall(r"(name|type):\s*:?\"?(\w+)", t(pko))
                        pkn = dict(found).get("name", pkn)
                        pkt = ECTO_TYPES.get(dict(found).get("type", ""), pkt) if "type" in dict(found) else pkt
                    tbl.columns.append({"name": pkn, "type": pkt, "default": True})
                    tbl.primary_key = pkn
            tbl.defined_at.append(f"{f.rel}:{n.start_point[0] + 1}")
            if do is None:
                continue
            for s in kids(do):
                if s.type == "identifier" and t(s) == "timestamps":
                    for c in ("inserted_at", "updated_at"):
                        tbl.columns.append({"name": c, "type": "timestamp"})
                    continue
                if s.type != "call":
                    continue
                smn, sfn = call_target(s)
                sp, skw, _ = call_args(s)
                if sfn == "timestamps":
                    for c in ("inserted_at", "updated_at"):
                        if c in skw and t(skw[c]) == "false":
                            continue
                        cname = t(skw[c]).lstrip(":") if c in skw else c
                        tbl.columns.append({"name": cname, "type": "timestamp"})
                    continue
                if not sp or sp[0].type != "atom":
                    continue
                col = t(sp[0])[1:]
                if sfn in ("add", "add_if_not_exists", "modify"):
                    ty = ""
                    if len(sp) > 1:
                        tyn = sp[1]
                        if tyn.type == "atom":
                            ty = ECTO_TYPES.get(t(tyn)[1:], t(tyn)[1:])
                        elif tyn.type == "call" and call_target(tyn)[1] == "references":
                            ty = "bigint" if "type" not in call_args(tyn)[1] else ECTO_TYPES.get(t(call_args(tyn)[1]["type"])[1:], "bigint")
                        elif tyn.type == "tuple":
                            inner = kids(tyn)[-1] if kids(tyn) else None
                            ty = ECTO_TYPES.get(t(inner).lstrip(":"), "text") + "[]"
                        else:
                            st = string_text(tyn)
                            ty = st[0] if st else "text"
                    key = t(skw.get("primary_key")) == "true"
                    if key:
                        tbl.primary_key = col
                        tbl.columns = [c for c in tbl.columns if c["name"] != "id" or col == "id"]
                    existing = [c for c in tbl.columns if c["name"] == col]
                    if existing:
                        existing[0]["type"] = ty or existing[0]["type"]
                    else:
                        tbl.columns.append({"name": col, "type": ty})
                    if key and (ty == "uuid" or ty.endswith("serial")):
                        # `add :id, :binary_id, primary_key: true`: Ecto's schema generates the uuid on insert
                        next(c for c in tbl.columns if c["name"] == col)["default"] = True
                elif sfn == "remove":
                    tbl.columns = [c for c in tbl.columns if c["name"] != col]
    return out


def build_tables(ix: Index, files: list) -> list[Table]:
    by_name: dict[str, Table] = {}
    for m in ix.mods.values():
        if not m.table or m.clickhouse_schema:
            continue
        name = ix.table_of(m)
        if name in by_name:
            continue
        cols = []
        for fname, (col, ty) in m.fields.items():
            base = ty.lstrip(":")
            sqlty = ECTO_TYPES.get(base, "")
            if not sqlty:
                if ty.startswith("{:array"):
                    inner = re.search(r":(\w+)\}?$", ty)
                    sqlty = ECTO_TYPES.get(inner.group(1), "text") + "[]" if inner else "text[]"
                elif "Enum" in ty:
                    sqlty = "varchar(255)"
                else:
                    sqlty = "text"
            if col == "id" and base in ("id", "") and m.pk == ["id"]:
                sqlty = "bigserial"
            cols.append({"name": col, "type": sqlty})
            if m.pk == [fname] and sqlty in ("bigserial", "uuid"):
                cols[-1]["default"] = True      # `@primary_key {:id, :binary_id, autogenerate: true}`: filled on insert
        by_name[name] = Table(name=name, columns=cols, primary_key=", ".join(m.pk),
                              defined_at=[f"{m.f.rel}:{m.schema_line}"], test_only=m.f.test)
    mig = migration_tables(files, by_name)
    for name, tbl in mig.items():
        if name in by_name:
            # the migrations' column types are SQL; the schema may lack columns it does not map
            have = {c["name"]: c for c in by_name[name].columns}
            for c in tbl.columns:
                if c["name"] in have:
                    if c["type"]:
                        have[c["name"]]["type"] = c["type"]
                    if c.get("default"):
                        have[c["name"]]["default"] = True
                else:
                    by_name[name].columns.append(dict(c))
            by_name[name].defined_at.extend(tbl.defined_at[:3])
            by_name[name].indexes.extend(i for i in tbl.indexes if i not in by_name[name].indexes)
        elif tbl.columns:
            by_name[name] = tbl
    return list(by_name.values())


# ---------------------------------------------------------------------------------------------- entry
def run(root: Path, files: list) -> list[RawSite]:
    STATS.clear()
    TABLES.clear()
    ix = Index()
    for f in files:
        try:
            ix.add_file(f)
        except RecursionError:
            continue
    ix.finish()
    uses_ecto = any(m.table or m.repo_engine is not None for m in ix.mods.values())
    if not uses_ecto:
        return []
    try:
        TABLES.extend(build_tables(ix, files))
    except Exception:
        pass
    r = Run(ix, files)
    out: list[RawSite] = []
    for f in files:
        if b"Repo" not in f.src:
            continue
        try:
            r._scan_file(f)
        except RecursionError:
            continue
    out.extend(r.out)
    return out


def summary_extras() -> dict:
    return STATS.summary()


def tables() -> list:
    out = list(TABLES)
    TABLES.clear()
    return out
