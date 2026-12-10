"""pop (github.com/gobuffalo/pop): the SQL a connection or query call stands for.

`tx.Q().Where("org_id = ?", id).Order("created_at desc").All(&rows)` is written as the statement pop sends:
`SELECT rows.id, rows.org_id, ... FROM rows AS rows WHERE org_id = ? ORDER BY created_at desc`. The evaluation of
chains, variables and conditional `q = q.Where(...)` is shared with the other Go builders (orm_go.Ev); this module
holds pop's model mapping, its query operations and the statements each terminal runs.

The model struct gives the table and columns: `TableName()` when it returns one literal, else the struct name
underscored and pluralised; a field's column is its `db` tag (`db:"-"` is not a column, an untagged exported field
keeps its Go name, as pop does); `rw:"r"` columns are read but never written; `has_many`, `has_one`, `belongs_to`
and `many_to_many` fields are associations, which Eager() and Load() read with one more query each.
`RawQuery(sql, ...)` is SQL text: the string extractor reports it, this module does not.
"""

from __future__ import annotations

from tree_sitter import Node

from .base import trim
from .go import GoFile, _txt
from . import orm_go_types as T
from .orm_go_types import Col, Model, Rel, TypeRef

LIB = "pop"
# Connection or Query methods that start (or add to) a query
STARTS = {"Q", "Where", "Select", "Order", "Limit", "Paginate", "PaginateFromParams", "Eager", "EagerPreload", "Join",
          "LeftJoin", "RightJoin", "InnerJoin", "LeftOuterJoin", "RightOuterJoin", "GroupBy", "Having", "Scope",
          "BelongsTo", "BelongsToAs", "BelongsToThrough", "RawQuery", "Clone"}
# Methods of a Connection that hand back the connection (or a transaction of it)
SESSION = {"WithContext", "Context", "NewTransaction", "NewTransactionContext", "NewTransactionContextOptions", "Transaction",
           "TransactionContext", "TransactionContextOptions", "Rollback", "Commit", "Open", "Close", "TX", "Store",
           "MigrationTableName", "String", "URL", "Dialect", "Timestamp"}
TERMINALS = {"Find", "First", "Last", "All", "Count", "CountByField", "Exists", "Create", "ValidateAndCreate", "Update",
             "ValidateAndUpdate", "UpdateColumns", "Save", "ValidateAndSave", "Destroy", "Delete", "Reload", "Load", "Exec",
             "ExecWithCount"}
JOINS = {"Join": "JOIN", "LeftJoin": "LEFT JOIN", "RightJoin": "RIGHT JOIN", "InnerJoin": "INNER JOIN",
         "LeftOuterJoin": "LEFT OUTER JOIN", "RightOuterJoin": "RIGHT OUTER JOIN"}
REL_TAGS = {"has_many": "has_many", "has_one": "has_one", "belongs_to": "belongs_to", "many_to_many": "many2many"}


def O():
    from . import orm_go
    return orm_go


# ---- models ----------------------------------------------------------------------------------------------------

def underscore(name: str) -> str:
    """flect.Underscore as pop names tables and foreign keys: `UserID` -> user_id, `HTTPLog` -> http_log."""
    return T.gorm_name(name)


def model(types, ref: TypeRef, key: tuple[str, str]) -> Model:
    gf, spec = types.decls[key[0]][key[1]]
    name = key[1].split("@")[0]
    named = types._table_name(ref, key)
    m = Model(name=name, dir=key[0], lib=LIB, table=named or T.plural(underscore(name)),
              table_basis="TableName" if named else "convention", defined_at=f"{gf.rel}:{spec.start_point[0] + 1}")
    _fields(types, ref, m, 0)
    m.alias = m.table.replace(".", "_")
    return m


def _fields(types, ref: TypeRef, m: Model, depth: int) -> None:
    for fname, ftype, tags, fgf, _fd in types.fields(ref):
        tag = tags.get("db")
        fref = TypeRef(ftype, fgf)
        if not fname:
            if tag is None and depth < 4 and types.struct_node(fref) is not None:
                _fields(types, fref, m, depth + 1)
            continue
        if not fname[0].isupper():
            continue
        rel = next((k for k in REL_TAGS if k in tags), "")
        if rel:
            m.relations[fname] = Rel(fname, REL_TAGS[rel], fref, tags.get("fk_id", ""), "",
                                     tags[rel] if rel == "many_to_many" else "")
            continue
        if tag is not None:
            m.tagged = True
        name = (tag or "").split(",")[0].strip() or fname
        if name == "-":
            continue
        col = Col(name=name, field=fname, type=ftype, pk=name == "id")
        col.autoincr = col.pk and T.base_type(ftype)[0].lstrip("*") in ("int", "int64", "int32", "uint", "uint64", "uint32")
        rw = tags.get("rw", "")
        if rw == "r":
            col.role = "readonly"
        elif rw == "w":
            col.role = "writeonly"
        elif name in ("created_at", "updated_at"):
            col.role = name.split("_")[0]
        m.cols.append(col)


def declared(types, gf: GoFile, name: str, text: str) -> bool:
    """A struct the project declares as a pop table: `db` tags and its own TableName(). A struct with `db` tags alone
    may be any row type (sqlx reads the same tag), so it is a table only once a pop statement uses it."""
    return 'db:"' in text and (name, "TableName") in types.methods.get(gf.dir, {})


# ---- operations -------------------------------------------------------------------------------------------------

def _expr(ev, gf: GoFile, args: list[Node], at: Node, env, depth: int) -> str:
    return ev.text(gf, args[0], at, env, depth) if args else ""


def apply(ev, q, name: str, args: list[Node], call: Node, gf: GoFile, at: Node, env, depth: int):  # noqa: C901
    Om = O()
    ex = lambda: _expr(ev, gf, args, at, env, depth)      # noqa: E731
    if name in SESSION and not q.kind:
        return q
    if not q.kind:
        if name not in STARTS:
            return q              # a method of the connection itself, or of a type that wraps it: no query yet
        q = q.clone()             # a Connection method gives a new Query; the connection is unchanged
        q.kind = "select"
    if name == "RawQuery":
        q.flags.add("raw")
    elif name == "Where" and args:
        q.and_(ex())
    elif name == "Select" and args:
        q.cols.extend(ev.texts(gf, args, at, env, depth))
        q.flags.add("columns")
    elif name == "Order" and args:
        q.order.append(ex())
    elif name == "GroupBy" and args:
        q.group.append(", ".join(ev.texts(gf, args, at, env, depth)))
    elif name == "Having" and args:
        q.having.append(ex())
    elif name in JOINS and args:
        table = ev.text(gf, args[0], at, env, depth)
        on = ev.text(gf, args[1], at, env, depth) if len(args) > 1 else ""
        q.joins.append(f"{JOINS[name]} {table}" + (f" ON {on}" if on else ""))
    elif name == "Limit" and args:
        q.limit = ev.num(args[0])
    elif name == "Paginate":
        q.limit, q.offset = "?", "?"
        q.flags.add("paginated")
    elif name == "PaginateFromParams":
        q.limit, q.offset = "?", "?"
        q.flags.add("paginated")
    elif name in ("Eager", "EagerPreload"):
        q.flags.add("eager")
        names = ev.texts(gf, args, at, env, depth) if args else []
        q.preloads.extend(names or ["*"])
        if name == "EagerPreload":
            q.flags.add("preload")
    elif name in ("BelongsTo", "BelongsToAs") and args:
        owner = ev.types.model(ev.types.type_of(gf, args[0], at), LIB)
        col = ev.text(gf, args[1], at, env, depth) if name == "BelongsToAs" and len(args) > 1 else (
            underscore(owner.name) + "_id" if owner is not None else "")
        q.and_(f"{col} = ?" if col else Om.marker(_txt(call)))
    elif name in ("Scope", "BelongsToThrough"):
        q.tail.append(Om.marker("." + name + _txt(call.child_by_field_name("arguments"))))
        q.dynamic = True
    elif name not in STARTS and name not in SESSION:
        q.notes.append(f".{name}() is not shown")
    return q


# ---- statements -------------------------------------------------------------------------------------------------

def _select(q, m: Model, extra_where: str = ""):
    """A clone of q as pop's SELECT of the model: `alias.col` for every readable column, FROM table AS alias."""
    s = q.clone()
    s.kind = "select"
    s.model = None
    s.table = f"{T.ident(m.table)} AS {T.ident(m.alias)}"
    if not s.cols:
        s.cols = [f"{T.ident(m.alias)}.{T.ident(c.name)}" for c in m.cols if c.role != "writeonly"]
    s.and_(extra_where)
    return s


def _count(q, m: Model) -> str:
    from .orm_go import render
    inner = _select(q, m)
    inner.order, inner.limit, inner.offset = [], "", ""
    return f"SELECT COUNT(*) AS row_count FROM ({render(inner)}) a"


def _eager(ev, q, m: Model, names: list[str], notes: list[str]) -> list[tuple[str, str]]:
    """The query pop runs for each association Eager() or Load() names (one per loaded row)."""
    from .orm_go import Q, render
    out: list[tuple[str, str]] = []
    wanted = list(m.relations) if "*" in names or not names else [n.split(".")[0] for n in names]
    for rel_name in dict.fromkeys(wanted):
        rel = m.relations.get(rel_name)
        target = ev.types.model(rel.target, LIB) if rel is not None else None
        if rel is None or target is None or not target.cols:
            notes.append(f"Eager({rel_name}): the association is not a model this scan can read")
            continue
        target.used = True
        owner_fk = rel.foreign_key or underscore(m.name) + "_id"
        if rel.kind == "belongs_to":
            cond = "id = ?"
        elif rel.kind == "many2many":
            join = rel.join_table or "_".join(sorted([m.table, target.table]))
            cond = f"id in (select {underscore(target.name)}_id from {join} where {underscore(m.name)}_id = ?)"
        else:
            cond = f"{owner_fk} = ?"
        s = _select(Q(LIB, "select"), target, cond)
        if rel.kind in ("belongs_to", "has_one"):
            s.limit = "1"
        out.append((render(s), target.name))
    if out:
        notes.append("Eager: one more query per association" + (" for each loaded row" if "preload" not in q.flags else ""))
    return out


def final(ev, q, name: str, args: list[Node], call: Node, gf: GoFile, bind) -> list:  # noqa: C901
    """The statements a terminal runs."""
    Om = O()
    Stmt, Unresolved, render = Om.Stmt, Om.Unresolved, Om.render
    if name in ("Exec", "ExecWithCount"):
        raise Unresolved("Exec() runs the SQL of RawQuery(): the string extractor reports it")
    dest = args[0] if args else None
    if dest is None:
        raise Unresolved(f"{name}() with no model")
    m = ev.targets(gf, dest, call, LIB, bind)[0][0]
    if m is None or not m.cols:
        raise Unresolved("no table: the destination is not a model this scan can read" + Om._what(dest))
    m.used = True
    notes = list(q.notes)
    conf = "medium" if q.dynamic or notes else "high"
    eng = q.engine
    alias = T.ident(m.alias)
    pk = (m.pk or ["id"])[0]

    def stmt(sql: str, op: str, more: list[str] | None = None) -> Stmt:
        return Stmt(sql, op, m.name, "medium" if more else conf, notes + (more or []), eng)

    def tail_of(s: str) -> str:
        return " ".join([s] + [f"/* {t} */" for t in q.tail if t and t not in s])

    out: list[Stmt] = []
    if name in ("Find", "First", "Last", "All", "Reload", "Load"):
        extra_notes: list[str] = []
        if name != "Load":
            s = _select(q, m, f"{alias}.{T.ident(pk)} = ?" if name in ("Find", "Reload") else "")
            if name == "Last":
                s.order = ["created_at DESC", "id DESC"]
            if name != "All":
                s.limit = "1"
            out.append(stmt(render(s), "select"))
            if name == "All" and "paginated" in q.flags:
                out.append(stmt(_count(q, m), "count", ["Paginate: the total is counted beside the page"]))
        names = q.preloads if name != "Load" else (ev.texts(gf, args[1:], call) or ["*"])
        if names:
            for sql, target in _eager(ev, q, m, names, extra_notes):
                out.append(Stmt(sql, "select", target, "medium", notes + extra_notes, eng))
        if not out:
            raise Unresolved("Load(): no association of the model is readable")
        return out
    if name in ("Count", "CountByField"):
        return [stmt(_count(q, m), "count")]
    if name == "Exists":
        return [stmt(f"SELECT EXISTS ({render(_select(q, m))})", "select")]
    listed = ev.texts(gf, args[1:], call) if len(args) > 1 else []
    unknown = [c for c in listed if Om._is_marker(c) or not c]      # column names decided at run time
    excluded = {c.strip('"`') for c in listed if c not in unknown}
    if unknown:
        notes.append(f"{name}(): the columns {'listed' if name == 'UpdateColumns' else 'left out'} are decided at run time")
        conf = "medium"
    writable = [c for c in m.cols if c.role not in ("readonly",)]
    if name in ("Create", "ValidateAndCreate", "Save", "ValidateAndSave"):
        cols = [c.name for c in writable if not c.autoincr and c.name not in excluded]
        sql = f"INSERT INTO {T.ident(m.table)} ({', '.join(T.ident(c) for c in cols)}) VALUES ({', '.join('?' for _ in cols)})"
        if any(c.autoincr for c in m.cols):
            sql += f" RETURNING {T.ident(pk)}"
        more = ["Save: an insert when the ID is zero, else an update"] if "Save" in name else None
        if "eager" in q.flags:
            more = (more or []) + ["Eager: the associations are written too"]
        out.append(stmt(tail_of(sql), "insert", more))
        if "Save" not in name:
            return out
    if name in ("Update", "ValidateAndUpdate", "UpdateColumns", "Save", "ValidateAndSave"):
        if name == "UpdateColumns" and unknown:
            names = [Om.marker(", ".join(_txt(a) for a in args[1:]) + " = ?")]
        elif name == "UpdateColumns" and excluded:
            names = [c for c in listed if c in excluded]
            if m.role("updated") and m.role("updated") not in names:
                names.append(m.role("updated"))
        else:
            names = [c.name for c in writable if not c.pk and c.role != "created" and c.name not in excluded]
        if not names:
            raise Unresolved("an update with no columns")
        sets = ", ".join(c if Om._is_marker(c) else f"{T.ident(c)} = ?" for c in names)
        if unknown and name != "UpdateColumns":
            sets += " /* " + Om.marker("except " + ", ".join(unknown)) + " */"
        sql = f"UPDATE {T.ident(m.table)} SET {sets} WHERE {T.ident(pk)} = ?"
        more = ["Save: an insert when the ID is zero, else an update"] if "Save" in name else None
        out.append(stmt(tail_of(sql), "update", more))
        return out
    if name == "Destroy":
        return [stmt(f"DELETE FROM {T.ident(m.table)} WHERE {T.ident(pk)} = ?", "delete")]
    if name == "Delete":
        if not q.where:
            raise Unresolved("Delete() with no Where: every row of the table")
        s = q.clone()
        s.kind, s.model, s.table, s.cols, s.order, s.limit = "delete", None, T.ident(m.table), [], [], ""
        return [stmt(render(s), "delete")]
    raise Unresolved(f"{name}() is not translated" + (f" | {trim(_txt(call), 60)}" if call is not None else ""))
