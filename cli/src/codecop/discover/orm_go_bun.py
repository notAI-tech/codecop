"""bun (github.com/uptrace/bun, and packages of a repository shaped like it, such as uptrace's ClickHouse `ch`):
the SQL a query-builder chain stands for.

`db.NewSelect().Model(&users).Where("org_id = ?", id).Order("created_at DESC").Limit(10).Scan(ctx)` is
written as the statement bun sends: `SELECT "user"."id", ... FROM users AS "user" WHERE org_id = ? ORDER BY
created_at DESC LIMIT 10`. The evaluation of chains, variables and conditional `q = q.Where(...)` is shared with
the other Go builders (orm_go.Ev); this module holds bun's operations and the final statement per terminal.

The model struct gives the table and columns (orm_go_types.Types._bun_model: `bun:"table:x,alias:y"` on the
embedded bun.BaseModel, else the underscored plural of the struct name). bun's own placeholders are filled in:
`?TableAlias`, `?TableName`, `?TableColumns`, `?PKs`; `bun.Ident(x)` passed for a `?` is the identifier it names,
`bun.Safe(s)` the text, a sub-query its SELECT. Anything else decided at run time is a «run-time part»; when no
table can be named the call is counted with the reason, never written.
"""

from __future__ import annotations

import re

from tree_sitter import Node

from .base import trim
from .go import STRING_TYPES, GoFile, _strip_parens, _txt, call_args, callee_name
from . import orm_go_types as T

NOOP = {"Context", "Conn", "DB", "Err", "Bulk", "OmitZero", "Comment", "Returning_", "Dialect", "Operation", "Query",
        "QueryBuilder", "Apply_", "Model_", "WhereDeleted_", "Clone", "String", "AppendQuery", "NewSelect_"}
STARTS = {"NewSelect": "select", "NewInsert": "insert", "NewUpdate": "update", "NewDelete": "delete",
          "NewCreateTable": "create_table", "NewDropTable": "drop_table", "NewCreateIndex": "create_index",
          "NewDropIndex": "drop_index", "NewTruncateTable": "truncate", "NewAddColumn": "add_column",
          "NewDropColumn": "drop_column", "NewRaw": "raw", "NewMerge": "merge", "NewValues": "values"}
WHERE_OPS = {"Where", "WhereOr", "WhereGroup", "WherePK", "WhereDeleted", "WhereAllWithDeleted", "Having"}


def O():
    from . import orm_go
    return orm_go


# ---- arguments ------------------------------------------------------------------------------------------------

def _bun_package(ev, gf: GoFile, alias: str) -> bool:
    """`bun.` or a repository's own bun-shaped package (`ch.Name(...)`)."""
    path = gf.imports.get(alias, "")
    if not path:
        return False
    if T.import_lib(path) == "bun":
        return True
    target = ev.ctx.import_dir(gf.dir, path)
    return target is not None and ev.types.bun_shaped(target)


def _bun_value(ev, gf: GoFile, node: Node, at: Node, env, depth: int) -> str | None:
    """What `?` stands for when this argument fills it: an identifier (bun.Ident), text (bun.Safe), a sub-query,
    or None for a bound value."""
    n = _strip_parens(node)
    if n is None or n.type != "call_expression":
        return None
    name, recv, _d = callee_name(n.child_by_field_name("function"))
    args = call_args(n)
    if recv is not None and recv.type == "identifier" and _bun_package(ev, gf, _txt(recv)):
        if name in ("Ident", "Name") and args:
            return ", ".join(ev.texts(gf, args, at, env, depth))
        if name == "Safe" and args:
            return ev.text(gf, args[0], at, env, depth)
        if name in ("In", "List", "Tuple"):
            return None
        return None
    v = ev.eval(gf, n, at, env, depth + 1)
    if isinstance(v, O().Q) and v.lib == "bun":
        sub = select_text(v)
        return f"({sub})" if sub else None
    return None


def expr(ev, gf: GoFile, args: list[Node], at: Node, env, depth: int) -> str:
    """bun's query text with its arguments: `"? = ?", bun.Ident("x"), v` -> `x = ?`."""
    if not args:
        return ""
    a0 = _strip_parens(args[0])
    if a0 is not None and a0.type not in STRING_TYPES:
        v = ev.eval(gf, a0, at, env, depth + 1)
        if isinstance(v, O().Q) and v.lib == "bun":
            sub = select_text(v)
            return f"({sub})" if sub else O().marker(_txt(a0))
    s = ev.text(gf, args[0], at, env, depth)
    rest = args[1:]
    if not rest or "?" not in s:
        return s
    if len(rest) == 1 and rest[0].type == "variadic_argument":
        return s
    out, i = [], 0
    for piece in re.split(r"(\?(?![A-Za-z_\d]))", s):
        if piece == "?":
            got = _bun_value(ev, gf, rest[i], at, env, depth) if i < len(rest) else None
            out.append(got if got is not None else "?")
            i += 1
        else:
            out.append(piece)
    return "".join(out)


def model_of(ev, gf: GoFile, arg: Node, at: Node):
    """The model a `Model(...)` argument names: `&users`, `user`, `(*User)(nil)`, `new(User)`."""
    a = _strip_parens(arg)
    if a is not None and a.type == "call_expression":
        fn = _strip_parens(a.child_by_field_name("function"))
        if fn is not None and fn.type in ("pointer_type", "unary_expression", "parenthesized_type") or (
                a.child_by_field_name("function") is not None and a.child_by_field_name("function").type == "parenthesized_expression"):
            inner = _txt(a.child_by_field_name("function")).strip("()").strip()
            return ev.types.model(T.TypeRef(inner, gf), "bun")
    return ev.types.model(ev.types.type_of(gf, arg, at), "bun")


# ---- operations -----------------------------------------------------------------------------------------------

def apply(ev, q, name: str, args: list[Node], call: Node, gf: GoFile, at: Node, env, depth: int):  # noqa: C901
    Om = O()
    tx = lambda n: ev.text(gf, n, at, env, depth)      # noqa: E731
    ex = lambda a: expr(ev, gf, a, at, env, depth)      # noqa: E731
    if name in STARTS:
        q.kind = STARTS[name]
        if name == "NewRaw":
            q.flags.add("raw")
        elif name in ("NewMerge", "NewValues"):
            q.notes.append(f"{name}() is not translated")
            q.flags.add("unsupported")
        return q
    if not q.kind:
        return q          # a method of the DB or Tx itself (BeginTx, RunInTx, WithNamedArg): no query yet
    if name == "Model" and args:
        a0 = _strip_parens(args[0])
        if a0 is not None and a0.type == "identifier" and _txt(a0) == "nil":
            return q
        m = model_of(ev, gf, args[0], at)
        if m is not None:
            q.model = m
            if not Om._empty_value(gf, args[0], at):
                q.flags.add("model_instance")
        else:
            q.flags.add("model_unknown")
            q.notes.append(f"Model({trim(_txt(args[0]), 40)}) is not a struct this scan can read")
    elif name in ("Table", "TableExpr", "ModelTableExpr") and args:
        text = ex(args) if name != "Table" else ", ".join(ev.texts(gf, args, at, env, depth))
        if name == "ModelTableExpr":
            q.table = text
            q.flags.add("model_table_expr")
        else:
            # bun lists Table()/TableExpr() after the model's own table; with no model the first one is the table
            q.from_extra = getattr(q, "from_extra", []) + [text]
    elif name == "Column" and args:
        cols = ev.texts(gf, args, at, env, depth)
        q.cols.extend(cols)
        q.flags.add("columns")
    elif name == "ColumnExpr" and args:
        q.cols.append(ex(args))
        q.flags.add("columns")
    elif name == "ExcludeColumn":
        q.omit.extend(ev.texts(gf, args, at, env, depth))
    elif name == "Where" and args:
        q.and_(ex(args))
    elif name == "WhereOr" and args:
        q.or_(ex(args))
    elif name == "WhereGroup" and len(args) >= 2:
        sep = tx(args[0]).strip().upper()
        inner = group(ev, gf, args[1], at, env, depth, q)
        if inner is None:
            inner = Om.marker(_txt(args[1]))
        (q.or_ if sep == "OR" else q.and_)(f"({inner})" if not Om._is_marker(inner) else inner)
    elif name == "WherePK":
        q.flags.add("where_pk")
        q.and_("\x06PK\x06")
    elif name == "WhereDeleted":
        q.flags.add("deleted_only")
    elif name == "WhereAllWithDeleted":
        q.flags.add("unscoped")
    elif name in ("Join",) and args:
        q.joins.append(ex(args))
    elif name in ("JoinOn", "JoinOnOr") and args and q.joins:
        cond = ex(args)
        last = q.joins[-1]
        kw = "OR" if name == "JoinOnOr" else "AND"
        q.joins[-1] = f"{last} {kw} {cond}" if re.search(r"\bON\b", last, re.I) else f"{last} ON {cond}"
    elif name == "Relation" and args:
        rel = tx(args[0])
        q.preloads.append(rel)
        if len(args) > 1:
            q.notes.append(f"Relation({rel}, …): the relation's own query is changed by a function")
    elif name in ("Order", "OrderExpr") and args:
        q.order.append(ex(args) if name == "OrderExpr" else ", ".join(ev.texts(gf, args, at, env, depth)))
    elif name in ("Group", "GroupExpr") and args:
        q.group.append(ex(args) if name == "GroupExpr" else ", ".join(ev.texts(gf, args, at, env, depth)))
    elif name == "Having" and args:
        q.having.append(ex(args))
    elif name == "Limit" and args:
        q.limit = ev.num(args[0])
    elif name == "Offset" and args:
        q.offset = ev.num(args[0])
    elif name == "Distinct":
        q.distinct = True
    elif name == "DistinctOn" and args:
        q.options.append(f"DISTINCT ON ({ex(args)})")
    elif name == "For" and args:
        q.suffix.append("FOR " + ex(args))
    elif name in ("With", "WithRecursive") and len(args) >= 2:
        sub = ev.eval(gf, args[1], at, env, depth + 1)
        body = select_text(sub) if isinstance(sub, Om.Q) and sub.lib == "bun" else ""
        q.prefix.append(f"WITH {'RECURSIVE ' if name == 'WithRecursive' else ''}{tx(args[0])} AS ({body or Om.marker(_txt(args[1]))})")
    elif name in ("Set", "SetColumn") and args:
        if name == "SetColumn" and len(args) >= 2:
            q.sets.append(f"{tx(args[0])} = {expr(ev, gf, args[1:], at, env, depth)}")
        else:
            q.sets.append(ex(args))
    elif name == "Value" and len(args) >= 2:
        q.flags.add("values")
        q.sets.append(f"{tx(args[0])} = {expr(ev, gf, args[1:], at, env, depth)}")
    elif name == "On" and args:
        q.suffix.append("ON " + ex(args))
        q.flags.add("on_conflict")
    elif name == "Ignore":
        q.flags.add("ignore")
    elif name == "Returning" and args:
        r = ex(args)
        if r.upper() != "NULL":
            q.flags.add("returning")
            q.suffix.append("RETURNING " + r)
    elif name in ("IfNotExists", "IfExists"):
        q.flags.add(name)
    elif name == "Cascade":
        q.flags.add("cascade")
    elif name == "Unique":
        q.flags.add("unique")
    elif name in ("Index",) and args:
        q.alias = tx(args[0])
    elif name == "ForceDelete":
        q.flags.add("force_delete")
    elif name in ("Union", "UnionAll", "Intersect", "Except") and args:
        sub = ev.eval(gf, args[0], at, env, depth + 1)
        body = select_text(sub) if isinstance(sub, Om.Q) and sub.lib == "bun" else ""
        q.suffix.append(f"{name.replace('All', ' ALL').upper()} ({body or Om.marker(_txt(args[0]))})")
    elif name == "Apply":
        if not (args and _txt(args[0]) == "nil"):
            q.tail.append(Om.marker("." + name + _txt(call.child_by_field_name("arguments"))))
            q.dynamic = True
    elif name in ("ForeignKey", "PartitionBy", "TableSpace", "WithForeignKeys", "ColumnExprs", "Temp", "Varchar"):
        q.flags.add("ddl_" + name)
        if name == "ForeignKey" and args:
            q.suffix.append(ex(args))
    elif name not in NOOP:
        q.notes.append(f".{name}() is not shown")
    return q


def group(ev, gf: GoFile, fn: Node, at: Node, env, depth: int, outer) -> str | None:
    """`WhereGroup(" AND ", func(q *bun.SelectQuery) *bun.SelectQuery { return q.Where(...).WhereOr(...) })`: the
    predicate the function adds, when its body is one return of a chain on its parameter."""
    Om = O()
    fn = _strip_parens(fn)
    if fn is None or fn.type != "func_literal":
        return None
    params = fn.child_by_field_name("parameters")
    pname = ""
    for p in params.named_children if params is not None else []:
        names = p.children_by_field_name("name")
        if names:
            pname = _txt(names[0])
    body = fn.child_by_field_name("body")
    stmts = [c for c in body.named_children if c.type != "comment"] if body is not None else []
    if not pname or len(stmts) != 1 or stmts[0].type != "return_statement" or not stmts[0].named_children:
        return None
    ret = stmts[0].named_children[0]
    if ret.type == "expression_list":
        ret = ret.named_children[0] if ret.named_children else None
    root, ops = Om.chain_of(ret) if ret is not None else (None, [])
    if root is None or root.type != "identifier" or _txt(root) != pname or not ops:
        return None
    probe = Om.Q("bun", outer.kind)
    probe.model = outer.model
    for name, args, call in ops:
        if name not in WHERE_OPS:
            return None
        apply(ev, probe, name, args, call, gf, call, env, depth + 1)
    return probe.where or None


# ---- the statement ----------------------------------------------------------------------------------------------

def _settle(q) -> None:
    """With no model and no ModelTableExpr, the first Table()/TableExpr() is the statement's table."""
    extra = getattr(q, "from_extra", [])
    if not q.table and q.model is None and extra:
        q.table, q.from_extra = extra[0], extra[1:]


def _from(q, with_extra: bool = True) -> str:
    _settle(q)
    extra = getattr(q, "from_extra", []) if with_extra else []
    if q.table:
        main = q.table
    elif q.model is not None:
        main = f"{T.ident(q.model.table)} AS {T.ident(q.model.alias)}"
    else:
        return ""
    return ", ".join([main] + extra)


def _alias(q) -> str:
    if q.model is not None and not q.table:
        return T.ident(q.model.alias)
    if q.model is not None and "model_table_expr" in q.flags:
        m = re.search(r"\bAS\s+([\w\"]+)\s*$", q.table, re.I)
        return m.group(1) if m else T.ident(q.model.alias)
    return ""


def _fill(q, text: str) -> str:
    """bun's own placeholders in a query text."""
    m = q.model
    if "?" not in text and "\x06" not in text:
        return text
    alias = _alias(q) or (T.ident(m.alias) if m is not None else "")
    if m is not None:
        text = text.replace("?TableAlias", alias).replace("?TableName", T.ident(m.table))
        text = text.replace("?TableColumns", ", ".join(f"{alias}.{T.ident(c.name)}" for c in m.cols))
        text = text.replace("?Columns", ", ".join(T.ident(c.name) for c in m.cols))
        pks = m.pk or ["id"]
        text = text.replace("?PKs", ", ".join(f"{alias}.{T.ident(p)}" for p in pks))
        pk_pred = " AND ".join(f"{alias + '.' if alias and q.kind == 'select' else ''}{T.ident(p)} = ?" for p in pks)
        if "model_instance" in q.flags or q.kind == "select":
            text = text.replace("\x06PK\x06", pk_pred)
        else:
            text = text.replace("\x06PK\x06", pk_pred)
    return text.replace("\x06PK\x06", "id = ?")


def _soft(q) -> str:
    m = q.model
    if m is None or q.table and "model_table_expr" not in q.flags:
        return ""
    col = m.role("deleted")
    if not col or "unscoped" in q.flags:
        return ""
    alias = _alias(q)
    ref = f"{alias}.{T.ident(col)}" if alias and q.kind == "select" else T.ident(col)
    return f"{ref} IS NOT NULL" if "deleted_only" in q.flags else f"{ref} IS NULL"


def _select_q(q):
    """A clone ready for render(): FROM with the alias, the model's columns, soft-delete filter, placeholders."""
    s = q.clone()
    s.kind = "select"
    s.table = _from(q)
    if not s.table:
        return None
    s.model = None
    alias = _alias(q)
    if not s.cols and q.model is not None:
        s.cols = [f"{alias}.{T.ident(c.name)}" if alias else T.ident(c.name) for c in q.model.cols
                  if c.name not in q.omit]
    s.and_(_soft(q))
    s.map_text(lambda t: _fill(q, t))
    return s


def select_text(q) -> str:
    """A bun SELECT builder as text (a sub-query, a WITH part), or ""."""
    from .orm_go import render
    if q.opaque or q.kind not in ("", "select"):
        return ""
    s = _select_q(q)
    return render(s) if s is not None else ""


def _relation_stmts(ev, q, notes_out: list[str]) -> list[tuple[str, str]]:
    """Relation("X"): a JOIN for has-one / belongs-to (added to the main statement), a second SELECT for
    has-many / m2m. Returns the extra statements as (sql, target name)."""
    from .orm_go import marker, render, Q
    out: list[tuple[str, str]] = []
    m = q.model
    for rel_name in q.preloads:
        first = rel_name.split(".")[0]
        if m is None or first not in m.relations:
            q.tail.append(marker(f"Relation({rel_name})"))
            q.dynamic = True
            continue
        rel = m.relations[first]
        target = ev.types.model(rel.target, "bun")
        if target is None:
            q.tail.append(marker(f"Relation({rel_name})"))
            q.dynamic = True
            continue
        target.used = True
        pairs = []
        for part in (rel.foreign_key or "").split(","):
            if "=" in part:
                a, _, b = part.partition("=")
                pairs.append((a.strip(), b.strip()))
        owner_alias = _alias(q) or T.ident(m.alias)
        ralias = T.ident(T.gonic_name(first))
        if rel.kind in ("has_one", "belongs_to"):
            if not pairs:
                if rel.kind == "belongs_to":
                    pairs = [(T.gonic_name(first) + "_id", (target.pk or ["id"])[0])]
                else:
                    pairs = [((m.pk or ["id"])[0], T.gonic_name(m.name) + "_id")]
            on = " AND ".join(f"{ralias}.{T.ident(b)} = {owner_alias}.{T.ident(a)}" for a, b in pairs)
            q.joins.append(f"LEFT JOIN {T.ident(target.table)} AS {ralias} ON {on}")
            if "columns" not in q.flags:
                q.flags.add("rel_cols")
                q.cols_rel = getattr(q, "cols_rel", []) + [f'{ralias}.{T.ident(c.name)} AS "{T.gonic_name(first)}__{c.name}"'
                                                          for c in target.cols]
        elif rel.kind == "has_many":
            if not pairs:
                pairs = [((m.pk or ["id"])[0], T.gonic_name(m.name) + "_id")]
            tq = Q("bun", "select")
            tq.model = target
            cond = " AND ".join(f"{T.ident(target.alias)}.{T.ident(b)} IN (?)" for _a, b in pairs)
            tq.and_(cond)
            s = _select_q(tq)
            if s is not None:
                out.append((render(s), target.name))
                notes_out.append(f"Relation({first}): has-many, loaded by a second query")
        else:
            q.tail.append(marker(f"Relation({rel_name}) {rel.kind}"))
            q.dynamic = True
    return out


def final(ev, q, name: str, args: list[Node], call: Node, gf: GoFile, bind) -> list:  # noqa: C901
    """The statements a terminal (Scan, Exec, Count, Exists, ScanAndCount, Rows) runs."""
    Om = O()
    Stmt, Unresolved, render, marker = Om.Stmt, Om.Unresolved, Om.render, Om.marker
    if "unsupported" in q.flags:
        raise Unresolved(f"{q.notes[-1] if q.notes else 'this query kind is not translated'}")
    kind = q.kind or "select"
    _settle(q)
    # Scan(ctx, &dest): with no Model(), the destination is the model
    if q.model is None and not q.table and name in ("Scan", "ScanAndCount", "Exec") and len(args) > 1:
        m = model_of(ev, gf, args[1], call)
        if m is not None:
            q.model = m
    if q.model is None and not q.table:
        if "model_unknown" in q.flags:
            raise Unresolved("the model is not a struct this scan can read")
        raise Unresolved("no table: neither Model() nor Table() names one")
    if q.model is not None:
        q.model.used = True
    target = q.model.name if q.model is not None and not q.table else Om._table_word(q.table)
    notes = list(q.notes)
    conf = lambda: "medium" if q.dynamic or notes else "high"      # noqa: E731
    eng = q.engine

    def stmt(sql: str, op: str, more: list[str] | None = None) -> Stmt:
        if not sql:
            raise Unresolved(Om._why_not(q))
        return Stmt(sql, op, target, conf() if not more else "medium", notes + (more or []), eng)

    table_plain = q.table or (T.ident(q.model.table) if q.model is not None else "")
    if kind == "select":
        extra_notes: list[str] = []
        extra = _relation_stmts(ev, q, extra_notes) if q.preloads else []
        s = _select_q(q)
        if s is None:
            raise Unresolved("no table")
        if "rel_cols" in q.flags and getattr(q, "cols_rel", None):
            s.cols = s.cols + q.cols_rel
        out = []
        if name in ("Count",):
            c = s.clone()
            c.cols, c.order, c.limit, c.offset = ["count(*)"], [], "", ""
            return [stmt(render(c), "count")]
        if name == "Exists":
            return [stmt(f"SELECT EXISTS ({render(s)})", "select")]
        out.append(stmt(render(s), "select", extra_notes or None))
        for sql, tname in extra:
            out.append(Stmt(sql, "select", tname, "medium", notes + extra_notes, eng))
        if name == "ScanAndCount":
            c = s.clone()
            c.cols, c.order, c.limit, c.offset = ["count(*)"], [], "", ""
            out.append(stmt(render(c), "count", ["ScanAndCount: the count runs beside the select"]))
        return out
    if kind == "insert":
        m = q.model
        if q.sets and "values" not in q.flags and "on_conflict" not in q.flags:
            pass
        cols: list[str]
        if q.cols:
            cols = [c for c in q.cols]
        elif m is not None:
            cols = [T.ident(c.name) for c in m.cols if not c.autoincr and c.role != "scanonly" and c.name not in q.omit]
        else:
            cols = []
        head = f"INSERT INTO {table_plain}"
        if cols:
            sql = f"{head} ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})"
        else:
            sql = f"{head} VALUES ({marker('values')})"
        suffix = list(q.suffix)
        if "on_conflict" in q.flags and q.sets:
            i = next(i for i, x in enumerate(suffix) if x.startswith("ON "))
            suffix.insert(i + 1, "SET " + ", ".join(q.sets))
        if "ignore" in q.flags and not any(x.startswith("ON CONFLICT") for x in suffix):
            suffix.insert(0, "ON CONFLICT DO NOTHING")
        sql = " ".join([sql] + [_fill(q, x) for x in suffix] + [f"/* {t} */" for t in q.tail])
        return [stmt(sql, "insert")]
    if kind == "update":
        s = q.clone()
        s.kind = "update"
        s.table = _from(q, with_extra=False)
        if getattr(q, "from_extra", []):
            s.joins = ["FROM " + ", ".join(q.from_extra)] + s.joins
        s.model = None
        m = q.model
        if not s.sets:
            if q.cols and m is not None:
                s.sets = [f"{c} = ?" for c in q.cols]
            elif m is not None:
                s.sets = [f"{T.ident(c.name)} = ?" for c in m.cols if not c.pk and c.role != "scanonly" and c.name not in q.omit]
            else:
                raise Unresolved("an update with no Set() and no model columns")
        if not s.where and "model_instance" in q.flags and m is not None:
            s.where = "\x06PK\x06"
            notes.append("no Where: bun updates the row with the primary key of the value given to Model()")
        s.and_(_soft(q))
        s.cols = []
        s.map_text(lambda t: _fill(q, t))
        return [stmt(render(s), "update")]
    if kind == "delete":
        s = q.clone()
        m = q.model
        s.table = _from(q, with_extra=False)
        if getattr(q, "from_extra", []):
            s.joins = ["USING " + ", ".join(q.from_extra)] + s.joins
        s.model = None
        if not s.where and "model_instance" in q.flags and m is not None:
            s.where = "\x06PK\x06"
            notes.append("no Where: bun deletes the row with the primary key of the value given to Model()")
        deleted = m.role("deleted") if m is not None else ""
        if deleted and "force_delete" not in q.flags:
            s.kind, s.sets = "update", [f"{T.ident(deleted)} = ?"]
            s.and_(_soft(q))
            notes.append("soft delete: the model has a soft_delete column")
        else:
            s.kind = "delete"
        s.map_text(lambda t: _fill(q, t))
        return [stmt(render(s), s.kind if s.kind == "delete" else "update")]
    # DDL builders
    m = q.model
    tname = table_plain
    if kind == "create_table":
        if m is None or not m.cols:
            raise Unresolved("CREATE TABLE with no model columns")
        cols = []
        for c in m.cols:
            if c.role == "scanonly":
                continue
            cols.append(f"{T.ident(c.name)} {sql_type(c)}" + (" PRIMARY KEY" if c.pk and len(m.pk) == 1 else ""))
        if len(m.pk) > 1:
            cols.append(f"PRIMARY KEY ({', '.join(T.ident(p) for p in m.pk)})")
        ine = "IF NOT EXISTS " if "IfNotExists" in q.flags else ""
        return [stmt(f"CREATE TABLE {ine}{tname} ({', '.join(cols + [x for x in q.suffix if x and not x.startswith('ON ')])})", "ddl")]
    if kind == "drop_table":
        return [stmt(f"DROP TABLE {'IF EXISTS ' if 'IfExists' in q.flags else ''}{tname}{' CASCADE' if 'cascade' in q.flags else ''}", "ddl")]
    if kind == "truncate":
        return [stmt(f"TRUNCATE TABLE {tname}", "ddl")]
    if kind == "create_index":
        if not q.alias or not q.cols:
            raise Unresolved("CREATE INDEX with no name or no columns in the chain")
        ine = "IF NOT EXISTS " if "IfNotExists" in q.flags else ""
        return [stmt(f"CREATE {'UNIQUE ' if 'unique' in q.flags else ''}INDEX {ine}{q.alias} ON {T.ident(m.table) if m is not None and not q.table else q.table} ({', '.join(q.cols)})", "ddl")]
    if kind == "drop_index":
        if not q.alias:
            raise Unresolved("DROP INDEX with no name in the chain")
        return [stmt(f"DROP INDEX {'IF EXISTS ' if 'IfExists' in q.flags else ''}{q.alias}", "ddl")]
    if kind == "add_column":
        if not q.cols:
            raise Unresolved("ADD COLUMN with no ColumnExpr")
        return [stmt(f"ALTER TABLE {tname} ADD COLUMN {'IF NOT EXISTS ' if 'IfNotExists' in q.flags else ''}{q.cols[0]}", "ddl")]
    if kind == "drop_column":
        if not q.cols:
            raise Unresolved("DROP COLUMN with no Column")
        return [stmt(f"ALTER TABLE {tname} DROP COLUMN {q.cols[0]}", "ddl")]
    raise Unresolved(f"{kind} queries are not translated")


_GO_SQL = {"string": "varchar", "bool": "boolean", "int": "bigint", "int64": "bigint", "int32": "integer", "int16": "smallint",
           "int8": "smallint", "uint": "bigint", "uint64": "bigint", "uint32": "bigint", "uint16": "integer", "uint8": "smallint",
           "float64": "double precision", "float32": "real", "time.Time": "timestamptz", "[]byte": "bytea",
           "json.RawMessage": "jsonb", "uuid.UUID": "uuid"}


def sql_type(c) -> str:
    """bun's `type:` tag, else bun's default for the Go type (pgdialect); a type it stores as JSON otherwise."""
    t = (c.type or "").strip()
    if t and not re.match(r"^[\*\[\]\w.]+$", t):
        return t                                  # already an SQL type from the tag (`type:text`, `varchar(64)`)
    if re.fullmatch(r"[a-z][a-z0-9 ()]*", t) and t not in _GO_SQL:
        return t
    base = t.lstrip("*")
    if c.pk and c.autoincr and base.startswith(("int", "uint")):
        return "bigserial"
    return _GO_SQL.get(base, "jsonb")
