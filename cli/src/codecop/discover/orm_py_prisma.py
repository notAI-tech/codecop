"""Prisma Client Python (`prisma_client.db.<model>.find_many(where={...})`) as SQL sites.

The Python client is generated from the same `schema.prisma` as the TypeScript one (orm_ts_prisma reads it: models,
@@map / @map names, relations), and its calls take keyword arguments that mirror the TypeScript object:

    await prisma_client.db.litellm_verificationtoken.find_unique(where={"token": hashed})
    ->  SELECT "token", "key_name", ... FROM "LiteLLM_VerificationToken" WHERE "token" = $1 LIMIT 1

A model is reached as `<client>.<model in lower case>` (`db.litellm_verificationtoken`, `tx.user`, `batcher.user`).
Translated: find_many, find_first, find_first_or_raise, find_unique, find_unique_or_raise, count, group_by, with
`where` (equality, None as IS NULL, `in`, `not_in`, `not`, `lt`/`lte`/`gt`/`gte`, `contains`/`startswith`/`endswith`,
`mode: "insensitive"`, AND / OR / NOT), `order`, `take`, `skip`, `distinct`, and each relation in `include` as the
extra statement Prisma runs for it (one IN over the keys of the rows the first returned). A `where` held in a
variable, a relation filter (`is`, `some`, `every`, `none`) and a value the source does not say are «run-time parts».
Writes (create, update, upsert, delete, *_many) are counted, not translated.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from .base import RawSite
from .orm_py import Emitter, Mod, Project, Stats, src

NAME = "prisma"
READS = {"find_many": "select", "find_first": "select", "find_first_or_raise": "select", "find_unique": "select",
         "find_unique_or_raise": "select", "count": "select", "group_by": "select"}
WRITES = {"create", "create_many", "update", "update_many", "upsert", "delete", "delete_many", "query_raw", "execute_raw", "query_first"}
CLIENT = re.compile(r"prisma|\bdb\b|\btx\b|transaction|batch", re.I)
OPS = {"lt": "<", "lte": "<=", "gt": ">", "gte": ">="}


def _key(node: ast.AST | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


class Call:
    def __init__(self, model, schema, mod: Mod):
        self.model, self.schema, self.mod = model, schema, mod
        self.engine = schema.engine or "postgres"
        self.n = 0
        self.notes: list[str] = []
        self.partial = False

    def q(self, name: str) -> str:
        return f'"{name}"' if self.engine == "postgres" else f"`{name}`" if self.engine == "mysql" else name

    def ph(self) -> str:
        self.n += 1
        return f"${self.n}" if self.engine == "postgres" else "?"

    def mark(self, node: ast.AST, why: str = "") -> str:
        self.partial = True
        if why:
            self.notes.append(why)
        return "«" + src(node)[:80].replace("»", ">") + "»"

    def column(self, field: str, model=None) -> str | None:
        f = (model or self.model).fields.get(field)
        if f is None or f.relation:
            return None
        return self.q(f.column)

    def where(self, node: ast.AST | None, model=None) -> str:
        model = model or self.model
        if node is None:
            return ""
        if not isinstance(node, ast.Dict):
            return self.mark(node, "the where is a variable")
        parts = []
        for k, v in zip(node.keys, node.values):
            key = _key(k)
            if key is None:
                parts.append(self.mark(v, "a where key chosen at run time"))
                continue
            if key in ("AND", "OR", "NOT"):
                items = v.elts if isinstance(v, (ast.List, ast.Tuple)) else [v]
                inner = [self.where(x, model) for x in items]
                inner = [x for x in inner if x]
                if not inner:
                    continue
                if key == "NOT":
                    parts.append("NOT (" + " AND ".join(inner) + ")")
                else:
                    parts.append("(" + f" {key} ".join(inner) + ")" if len(inner) > 1 else inner[0])
                continue
            field = model.fields.get(key)
            if field is None:
                parts.append(self.mark(v, f"`{key}` is not a field of {model.name}"))
                continue
            if field.relation:
                parts.append(self.mark(v, f"a filter on the relation {key}"))
                continue
            col = self.q(field.column)
            parts.append(self.filter(col, v))
        return " AND ".join(p for p in parts if p)

    def filter(self, col: str, v: ast.AST) -> str:
        if isinstance(v, ast.Constant) and v.value is None:
            return f"{col} IS NULL"
        if not isinstance(v, ast.Dict):
            return f"{col} = {self.ph()}"
        insensitive = any(_key(k) == "mode" and _key(x) == "insensitive" for k, x in zip(v.keys, v.values))
        out = []
        for k, x in zip(v.keys, v.values):
            op = _key(k)
            if op in ("mode", None):
                continue
            if op == "equals":
                out.append(f"{col} IS NULL" if isinstance(x, ast.Constant) and x.value is None else f"{col} = {self.ph()}")
            elif op == "not":
                out.append(f"{col} IS NOT NULL" if isinstance(x, ast.Constant) and x.value is None else
                           f"NOT ({self.filter(col, x)})" if isinstance(x, ast.Dict) else f"{col} <> {self.ph()}")
            elif op in ("in", "not_in"):
                items = x.elts if isinstance(x, (ast.List, ast.Tuple)) else None
                listed = ", ".join(self.ph() for _ in items) if items is not None else self.mark(x)
                out.append(f"{col} {'NOT IN' if op == 'not_in' else 'IN'} ({listed})")
            elif op in OPS:
                out.append(f"{col} {OPS[op]} {self.ph()}")
            elif op in ("contains", "startswith", "endswith"):
                like = "ILIKE" if insensitive and self.engine == "postgres" else "LIKE"
                out.append(f"{col} {like} {self.ph()}")
            else:
                out.append(self.mark(x, f"filter `{op}` not read"))
        return " AND ".join(out) if out else f"{col} = {self.ph()}"

    def order(self, node: ast.AST | None) -> str:
        if node is None:
            return ""
        items = node.elts if isinstance(node, (ast.List, ast.Tuple)) else [node]
        out = []
        for it in items:
            if not isinstance(it, ast.Dict):
                out.append(self.mark(it))
                continue
            for k, v in zip(it.keys, it.values):
                col = self.column(_key(k) or "")
                if col is None:
                    out.append(self.mark(it))
                    continue
                out.append(col + (" DESC" if _key(v) == "desc" else ""))
        return ", ".join(out)

    def number(self, node: ast.AST | None) -> str:
        if node is None:
            return ""
        if isinstance(node, ast.Constant) and isinstance(node.value, int):
            return str(node.value)
        return self.mark(node)

    def columns(self, model=None) -> str:
        model = model or self.model
        return ", ".join(self.q(f.column) for f in model.scalars())


def _kw(call: ast.Call, name: str) -> ast.AST | None:
    return next((k.value for k in call.keywords if k.arg == name), None)


def translate(call: ast.Call, op: str, model, schema, mod: Mod) -> list[tuple[str, str, list[str], bool]]:
    """[(sql, table, notes, partial)] for one read."""
    c = Call(model, schema, mod)
    table = c.q(model.table) if not model.schema or model.schema == "public" else f"{c.q(model.schema)}.{c.q(model.table)}"
    where = c.where(_kw(call, "where"))
    w = f" WHERE {where}" if where else ""
    if op == "count":
        sql = f"SELECT COUNT(*) FROM {table}{w}"
    elif op == "group_by":
        by = _kw(call, "by")
        cols = [c.column(_key(x) or "") for x in (by.elts if isinstance(by, (ast.List, ast.Tuple)) else [])]
        if not cols or any(x is None for x in cols):
            sql = f"SELECT {c.mark(by) if by is not None else '«by»'}, COUNT(*) FROM {table}{w} GROUP BY «by»"
        else:
            sql = f"SELECT {', '.join(cols)}, COUNT(*) FROM {table}{w} GROUP BY {', '.join(cols)}"
            c.notes.append("group_by: the aggregates it asks for are written as COUNT(*)")
    else:
        order = c.order(_kw(call, "order"))
        take = c.number(_kw(call, "take"))
        skip = c.number(_kw(call, "skip"))
        if op.startswith(("find_first", "find_unique")):
            take = "1"
        distinct = _kw(call, "distinct")
        head = "SELECT DISTINCT" if distinct is not None else "SELECT"
        if distinct is not None:
            c.notes.append("distinct: Prisma may deduplicate in the client instead")
        sql = (f"{head} {c.columns()} FROM {table}{w}" + (f" ORDER BY {order}" if order else "") + (f" LIMIT {take}" if take else "")
               + (f" OFFSET {skip}" if skip else ""))
    out = [(sql, model.table, list(dict.fromkeys(c.notes)), c.partial)]
    inc = _kw(call, "include")
    if isinstance(inc, ast.Dict) and op not in ("count", "group_by"):
        for k, v in zip(inc.keys, inc.values):
            name = _key(k)
            f = model.fields.get(name or "")
            if f is None or not f.relation or (isinstance(v, ast.Constant) and v.value is False):
                continue
            target = schema.models.get(f.type)
            if target is None:
                continue
            e = Call(target, schema, mod)
            ttable = e.q(target.table)
            back = None
            if f.fk:                       # this model holds the key: the parents by their key
                keys = [target.fields[r].column if r in target.fields else r for r in f.refs] or target.pk
                cond = f"{e.q(keys[0])} IN («{', '.join(f.fk)} of the {model.table} rows»)" if keys else "«keys»"
            else:                          # the other model holds it: the children by their foreign key
                back = next((x for x in target.fields.values() if x.relation and x.type == model.name and x.fk), None)
                cond = (f"{e.q(target.fields[back.fk[0]].column if back.fk[0] in target.fields else back.fk[0])} IN («keys of the {model.table} rows»)"
                        if back else "«keys»")
            out.append((f"SELECT {e.columns()} FROM {ttable} WHERE {cond}", target.table,
                        [f"include {name}: the extra statement Prisma runs for the relation"], "«keys»" in cond))
    return out


class Finder(ast.NodeVisitor):
    def __init__(self, mod: Mod, schemas, emitter: Emitter, stats: Stats):
        self.mod, self.schemas, self.out, self.stats = mod, schemas, emitter, stats
        self.func: list[str] = []
        self.loops = 0

    def _scope(self, node, name):
        self.func.append(name)
        loops, self.loops = self.loops, 0
        self.generic_visit(node)
        self.loops = loops
        self.func.pop()

    def visit_FunctionDef(self, node):
        self._scope(node, node.name)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node):
        self._scope(node, node.name)

    def _loop(self, node):
        self.loops += 1
        self.generic_visit(node)
        self.loops -= 1

    visit_For = visit_AsyncFor = visit_While = _loop

    def visit_Call(self, node: ast.Call):
        self.generic_visit(node)
        fn = node.func
        if not isinstance(fn, ast.Attribute) or (fn.attr not in READS and fn.attr not in WRITES):
            return
        holder = fn.value
        if not isinstance(holder, ast.Attribute):
            return
        recv = src(holder.value)
        if not CLIENT.search(recv):
            return
        model, schema = None, None
        for s in self.schemas:
            m = next((x for x in s.models.values() if x.name.lower() == holder.attr.lower()), None)
            if m is not None:
                model, schema = m, s
                break
        if model is None:
            return
        self.stats.seen += 1
        where = f"{self.mod.rel}:{node.lineno}"
        if fn.attr in WRITES:
            self.stats.miss("writes are not translated", where)
            return
        try:
            got = translate(node, fn.attr, model, schema, self.mod)
        except Exception as e:          # an odd call is counted, never fatal
            self.stats.miss(f"internal error ({type(e).__name__})", where)
            return
        symbol = ".".join(self.func[-2:]) if self.func else ""
        wrote = False
        for sql, table, notes, partial in got:
            wrote = self.out.emit(self.mod, node, symbol, sql, sink=src(fn)[:80], in_loop=self.loops > 0, model=model.name,
                                  operation="select", confidence="medium" if partial else "high", notes="; ".join(notes),
                                  engine=schema.engine or "") or wrote
        if wrote:
            self.stats.translated += 1


def run(root: Path, project: Project):
    """(sites, stats, tables): the Prisma Client Python reads of the project."""
    stats = Stats(NAME + "_py")
    emitter = Emitter(stats)
    if not any("prisma" in m.text for m in project.mods.values()):
        return [], stats, []
    from . import list_files
    from .orm_ts_prisma import load_schemas
    schemas = load_schemas(None, root, [f for f in list_files(root) if f.endswith(".prisma")])
    if not schemas:
        return [], stats, []
    for mod in project.mods.values():
        if "prisma" not in mod.text and ".db." not in mod.text:
            continue
        Finder(mod, schemas, emitter, stats).visit(mod.tree)
    return emitter.sites, stats, []
