"""Django querysets as data, and the SQL they stand for.

A queryset is a model plus a list of operations (`Op`), exactly as the chain states them. `Build` turns that list
into SQL the way Django's compiler does: real table and column names, joins for relation spans, the documented
SQL of each lookup. An operation that only applies on some run-time condition is written as a «run-time part».
"""

from __future__ import annotations

from .orm_django_models import Field, Model, Rel
from .orm_py import SETTINGS, marker, sql_literal, unmark

LOOKUPS = {"exact", "iexact", "contains", "icontains", "in", "gt", "gte", "lt", "lte", "startswith", "istartswith",
           "endswith", "iendswith", "range", "isnull", "regex", "iregex", "overlap", "contained_by", "has_key",
           "has_keys", "has_any_keys", "search", "trigram_similar", "trigram_word_similar", "unaccent", "isempty"}
EXTRACTS = {"year": "YEAR", "month": "MONTH", "day": "DAY", "hour": "HOUR", "minute": "MINUTE", "second": "SECOND",
            "week": "WEEK", "week_day": "DOW", "iso_week_day": "ISODOW", "quarter": "QUARTER", "iso_year": "ISOYEAR"}
TRANSFORMS = set(EXTRACTS) | {"date", "time", "lower", "upper", "length", "len", "trim"}
HIGH, MEDIUM, LOW = 0, 1, 2
CONF = {HIGH: "high", MEDIUM: "medium", LOW: "low"}


class Op:
    __slots__ = ("kind", "data", "optional", "line")

    def __init__(self, kind: str, data=None, optional: bool = False, line: int = 0):
        self.kind, self.data, self.optional, self.line = kind, data, optional, line

    def opt(self) -> "Op":
        return self if self.optional else Op(self.kind, self.data, True, self.line)


class QS:
    """A queryset value: immutable; every chained call makes a new one."""
    __slots__ = ("model", "ops", "roots", "conf", "notes", "state", "lazy", "sink", "qcls")

    def __init__(self, model: Model, ops: tuple = (), roots: frozenset = frozenset(), conf: int = HIGH, notes: tuple = (),
                 lazy=None, sink: str = "", qcls=None):
        self.model, self.ops, self.roots, self.conf, self.notes = model, ops, roots, conf, notes
        self.state = {"emitted": False}
        self.lazy = lazy        # (instance, accessor, length of ops when the related manager was made)
        self.sink = sink
        self.qcls = qcls        # the project's QuerySet subclass, when the manager names one

    def add(self, op: Op, *, conf: int | None = None, note: str = "", roots: frozenset = frozenset()) -> "QS":
        return QS(self.model, self.ops + (op,), self.roots | roots, max(self.conf, conf if conf is not None else HIGH),
                  self.notes + ((note,) if note and note not in self.notes else ()), self.lazy, self.sink, self.qcls)

    def with_(self, *, conf: int | None = None, note: str = "", roots: frozenset = frozenset()) -> "QS":
        return QS(self.model, self.ops, self.roots | roots, max(self.conf, conf if conf is not None else HIGH),
                  self.notes + ((note,) if note and note not in self.notes else ()), self.lazy, self.sink, self.qcls)

    def has(self, kind: str) -> bool:
        return any(o.kind == kind for o in self.ops)


def merge_qs(a: QS, b: QS) -> QS | None:
    """Two querysets a run-time condition chooses between: what they share, then each one's own operations as
    optional. None when they are not about the same model."""
    if a.model is not b.model:
        return None
    k = 0
    while k < len(a.ops) and k < len(b.ops) and a.ops[k] is b.ops[k]:
        k += 1
    if k == len(a.ops) == len(b.ops):
        return a
    # a branch that returns `.none()` sends nothing and walks no rows: what the other loads with is all that runs
    none_a, none_b = (any(o.kind == "none" and not o.optional for o in q.ops[k:]) for q in (a, b))
    if none_a != none_b:
        return b if none_a else a
    ops = a.ops[:k] + tuple(o.opt() for o in a.ops[k:]) + tuple(o.opt() for o in b.ops[k:])
    notes = a.notes + tuple(n for n in b.notes if n not in a.notes)
    out = QS(a.model, ops, a.roots | b.roots, max(a.conf, b.conf, MEDIUM), notes, a.lazy or b.lazy, a.sink or b.sink, a.qcls or b.qcls)
    return out


class Col:
    __slots__ = ("sql", "field", "rest", "multi", "agg", "model")

    def __init__(self, sql: str, field: Field | None, rest: list, multi: bool = False, agg: bool = False, model: Model | None = None):
        self.sql, self.field, self.rest, self.multi, self.agg, self.model = sql, field, rest, multi, agg, model


class Unresolved(Exception):
    """A lookup path that names no field: the predicate becomes a run-time part, never a guessed column."""


class Build:
    def __init__(self, model: Model, outer: "Build | None" = None, prefix: str = ""):
        self.model = model
        self.outer = outer
        self.used: dict[str, int] = {}
        self.joins: dict[tuple, list] = {}        # path -> [alias, table, kind, on]
        self._prefix = prefix
        self._pred_agg = False
        self.root = self._alias(model.table)
        self.where: list[str] = []
        self.having: list[str] = []
        self.annotations: dict[str, tuple[str, bool]] = {}     # name -> (sql, is aggregate)
        self.annot_selected: list[str] = []
        self.values: list[tuple[str | None, str]] | None = None
        self.flat = False
        self.only: list[str] | None = None
        self.defer: list[str] = []
        self.order: list[str] | None = None
        self.order_optional: list[str] = []
        self.distinct = False
        self.distinct_on: list[str] = []
        self.group_by: list[str] | None = None
        self.lo = None
        self.hi = None
        self.reverse = False
        self.none = False
        self.lock = ""
        self.sr: list[str] = []
        self.sr_all = False
        self.agg = False
        self.unresolved: list[str] = []
        self.conditional: list[str] = []
        self.multi_exclude = False
        self._ctx_left = False

    # ---- aliases and joins -------------------------------------------------------------------------------------
    def _alias(self, table: str) -> str:
        n = sum(self.used.values())
        self.used[table] = self.used.get(table, 0) + 1
        if self._prefix:
            return f"{self._prefix}{n}"
        return table if self.used[table] == 1 else f"T{n + 1}"

    def _from(self, table: str, alias: str) -> str:
        return table if alias == table else f"{table} {alias}"

    def join(self, path: tuple, table: str, on_left: str, on_right_col: str, *, left: bool) -> str:
        cur = self.joins.get(path)
        if cur is not None:
            if not left and cur[2] == "LEFT OUTER JOIN" and not self._ctx_left:
                cur[2] = "INNER JOIN"       # a filter on the joined row rules out the null-extended rows
            return cur[0]
        alias = self._alias(table)
        self.joins[path] = [alias, table, "LEFT OUTER JOIN" if left else "INNER JOIN", f"{on_left} = {alias}.{on_right_col}"]
        return alias

    def joins_sql(self) -> str:
        return "".join(f" {kind} {self._from(table, alias)} ON {on}" for alias, table, kind, on in self.joins.values())

    # ---- lookup paths ------------------------------------------------------------------------------------------
    def _owner_alias(self, model: Model, alias: str, path: tuple, f: Field) -> str:
        """The alias of the table that holds field `f`: the model's own, or a parent's (multi-table inheritance)."""
        cur, cur_alias, cur_path = model, alias, path
        guard = 0
        while f.owner is not None and f.owner is not cur and cur.parents and guard < 8:
            parent = cur.parents[0]
            link = cur.pk if cur.pk is not None and cur.pk.parent_link else None
            if cur.proxy:
                cur = parent
                guard += 1
                continue
            if link is None or parent.pk is None:
                break
            cur_path = cur_path + ("<parent>",)
            cur_alias = self.join(cur_path, parent.table, f"{cur_alias}.{link.column}", parent.pk.column, left=False)
            cur = parent
            guard += 1
        return cur_alias

    def resolve(self, path: str, *, left: bool = False) -> Col:
        """A lookup path (`author__profile__name__icontains`) to its column, adding the joins it spans."""
        parts = path.split("__")
        # an annotation by this name (its default alias may hold `__`: Count("id") is `id__count`)
        for k in range(len(parts), 0, -1):
            name = "__".join(parts[:k])
            if name in self.annotations and (k == 1 or name not in self.model.fields):
                sql, agg = self.annotations[name]
                return Col(sql, None, parts[k:], agg=agg)
        model, alias, jpath = self.model, self.root, ()
        multi = False
        i = 0
        left = left or self._ctx_left
        depth_limit = SETTINGS["orm_max_relation_depth"]
        while i < len(parts):
            if i > depth_limit:
                raise Unresolved(path)
            part = parts[i]
            rest = parts[i + 1:]
            f = model.pk if part == "pk" else model.fields.get(part)
            attname = False
            if f is None and part.endswith("_id"):
                f = model.fields.get(part[:-3])
                attname = f is not None and f.kind in ("fk", "o2o")
                if not attname:
                    f = None
            if f is not None:
                own = self._owner_alias(model, alias, jpath, f) if f.kind != "m2m" else alias
                if f.kind == "col" or attname:
                    if f.is_json and rest and not _is_lookup_tail(rest):
                        keys = []
                        while rest and rest[0] not in LOOKUPS:
                            keys.append(rest.pop(0))
                        args = ", ".join("'" + k.replace("'", "''") + "'" for k in keys)
                        return Col(f"JSON_EXTRACT_PATH_TEXT({own}.{f.column}, {args})", f, rest, multi, model=model)
                    return Col(f"{own}.{f.column}", f, rest, multi, model=model)
                target = f.target
                if f.kind in ("fk", "o2o"):
                    ends = not rest or _is_lookup_tail(rest, target)
                    to_pk = bool(rest) and target is not None and target.pk is not None and rest[0] in ("pk", target.pk.name) \
                        and _is_lookup_tail(rest[1:], None) and not f.to_field
                    if ends:
                        return Col(f"{own}.{f.column}", f, rest, multi, model=model)
                    if to_pk:
                        return Col(f"{own}.{f.column}", f, rest[1:], multi, model=model)
                    if target is None or not target.table or target.pk is None:
                        raise Unresolved(path)
                    jpath = jpath + (part,)
                    tcol = target.pk.column
                    if f.to_field and target.fields.get(f.to_field) is not None:
                        tcol = target.fields[f.to_field].column
                    alias = self.join(jpath, target.table, f"{own}.{f.column}", tcol, left=left and (f.null or self._has_left(jpath[:-1])))
                    model = target
                    i += 1
                    continue
                # many-to-many, forward
                if target is None or not f.m2m_table or not f.m2m_from or not f.m2m_to or model.pk is None or target.pk is None:
                    raise Unresolved(path)
                multi = True
                root_alias = self._owner_alias(model, alias, jpath, model.pk)
                thr = self.join(jpath + (part, "<through>"), f.m2m_table, f"{root_alias}.{model.pk.column}", f.m2m_from, left=True if left else False)
                if not rest or _is_lookup_tail(rest, target):
                    return Col(f"{thr}.{f.m2m_to}", target.pk, rest, True, model=target)
                if rest[0] in ("pk", target.pk.name) and _is_lookup_tail(rest[1:], None):
                    return Col(f"{thr}.{f.m2m_to}", target.pk, rest[1:], True, model=target)
                jpath = jpath + (part,)
                alias = self.join(jpath, target.table, f"{thr}.{f.m2m_to}", target.pk.column, left=left)
                model = target
                i += 1
                continue
            rel: Rel | None = model.reverse_query.get(part) or model.reverse.get(part)
            if rel is not None and model.pk is not None and rel.model.table and rel.model.pk is not None:
                multi = multi or rel.kind != "rev_o2o"
                far = rel.model
                here = self._owner_alias(model, alias, jpath, model.pk)
                if rel.kind in ("rev_fk", "rev_o2o"):
                    jpath = jpath + (part,)
                    alias = self.join(jpath, far.table, f"{here}.{model.pk.column}", rel.field.column, left=True if left else False)
                else:
                    f2 = rel.field
                    if not f2.m2m_table or not f2.m2m_from or not f2.m2m_to:
                        raise Unresolved(path)
                    thr = self.join(jpath + (part, "<through>"), f2.m2m_table, f"{here}.{model.pk.column}", f2.m2m_to, left=True if left else False)
                    if not rest or _is_lookup_tail(rest, far):
                        return Col(f"{thr}.{f2.m2m_from}", far.pk, rest, True, model=far)
                    jpath = jpath + (part,)
                    alias = self.join(jpath, far.table, f"{thr}.{f2.m2m_from}", far.pk.column, left=left)
                model = far
                if not rest or _is_lookup_tail(rest, far):
                    return Col(f"{alias}.{far.pk.column}", far.pk, rest, multi, model=far)
                i += 1
                continue
            raise Unresolved(path)
        raise Unresolved(path)

    # ---- predicates --------------------------------------------------------------------------------------------
    def lookup(self, key: str, val, *, negated: bool = False) -> str:
        """`key=val` of a filter() as SQL. `val` is a rendered-value function taking (build, lookup name)."""
        col = self.resolve(key)
        if col.agg:
            self._pred_agg = True
        sql = col.sql
        rest = list(col.rest)
        while rest and rest[0] in TRANSFORMS and (len(rest) > 1 or rest[0] not in LOOKUPS):
            t = rest.pop(0)
            if t in EXTRACTS:
                sql = f"EXTRACT({EXTRACTS[t]} FROM {sql})"
            elif t in ("date", "time"):
                sql = f"CAST({sql} AS {t.upper()})"
            elif t in ("length", "len"):
                sql = f"LENGTH({sql})" if t == "length" else f"CARDINALITY({sql})"
            else:
                sql = f"{t.upper()}({sql})"
        if len(rest) > 1:
            raise Unresolved(key)
        op = rest[0] if rest else "exact"
        if op not in LOOKUPS:
            raise Unresolved(key)
        v = val(self, op)
        f = col.field
        if op == "exact":
            if v == "NULL":
                return f"{sql} IS NULL"
            if f is not None and f.is_json and not col.sql.startswith("JSON_EXTRACT"):
                return f"{sql} = {v}"
            return f"{sql} = {v}"
        if op == "iexact":
            return f"UPPER({sql}) = UPPER({v})"
        if op in ("gt", "gte", "lt", "lte"):
            return f"{sql} {dict(gt='>', gte='>=', lt='<', lte='<=')[op]} {v}"
        if op == "in":
            return f"{sql} IN {v}" if v.startswith("(") else f"{sql} IN ({v})"
        if op == "isnull":
            if v == "TRUE":
                return f"{sql} IS NULL"
            if v == "FALSE":
                return f"{sql} IS NOT NULL"
            return f"({sql} IS NULL) = {v}"
        if op == "range":
            return f"{sql} BETWEEN {v}"
        if op in ("contains", "icontains") and f is not None and (f.is_json or f.type_name in ("ArrayField", "HStoreField")):
            return f"{sql} @> {v}"
        if op in ("contains", "startswith", "endswith", "icontains", "istartswith", "iendswith"):
            base = op.lstrip("i") if op.startswith("i") and op != "in" else op
            pat = {"contains": f"'%' || {v} || '%'", "startswith": f"{v} || '%'", "endswith": f"'%' || {v}"}[base]
            return f"UPPER({sql}) LIKE UPPER({pat})" if op.startswith("i") else f"{sql} LIKE {pat}"
        if op in ("regex", "iregex"):
            return f"REGEXP_LIKE({sql}, {v})" if op == "regex" else f"REGEXP_LIKE({sql}, {v}, 'i')"
        if op == "overlap":
            return f"{sql} && {v}"
        if op == "contained_by":
            return f"{sql} <@ {v}"
        if op == "isempty":
            return f"ISEMPTY({sql}) = {v}"
        raise Unresolved(key)

    # ---- applying a queryset's operations ---------------------------------------------------------------------
    def apply(self, qs: QS) -> "Build":
        for op in qs.ops:
            try:
                self._apply(op)
            except Unresolved as e:
                self.unresolved.append(str(e))
        return self

    def _apply(self, op: Op) -> None:
        k, d = op.kind, op.data
        if k == "where":
            fn, negate, label = d
            self._pred_agg = False
            was = self._ctx_left
            self._ctx_left = was or op.optional or negate
            try:
                sql = fn(self)
            except Unresolved:
                sql = marker(label)
                self.unresolved.append(label)
            finally:
                self._ctx_left = was
            if not sql:
                return
            if negate:
                sql = f"NOT ({sql})"
            if op.optional:
                sql = marker("optional: " + unmark(sql))
                self.conditional.append("filter")
            (self.having if self._pred_agg else self.where).append(sql)
        elif k == "mark":
            self.where.append(marker(("optional: " if op.optional else "") + d))
        elif k == "order":
            items = [fn(self) for fn in d]
            items = [x for x in items if x]
            if op.optional:
                self.order_optional = items
                self.conditional.append("order_by")
            else:
                self.order, self.order_optional = items, []
        elif k == "distinct":
            self.distinct = True
            self.distinct_on = [self.resolve(p, left=True).sql for p in d]
        elif k == "values":
            fields, flat = d
            vals = []
            for alias, fn, path in fields:
                if path and path in self.annotations:
                    vals.append((path, self.annotations[path][0]))
                    continue
                try:
                    vals.append((alias, fn(self)))
                except Unresolved:
                    self.unresolved.append(path or alias or "values()")
                    vals.append((alias, marker(path or alias or "value")))
            self.values = vals
            self.flat = flat
        elif k == "only":
            self.only = (self.only or []) + list(d) if d is not None else None
        elif k == "defer":
            self.defer = (self.defer + list(d)) if d is not None else []
        elif k == "sr":
            if d is None:
                self.sr_all = True
            elif d == []:
                self.sr, self.sr_all = [], False
            else:
                self.sr += [p for p in d if p not in self.sr]
        elif k == "annot":
            names, selected = d
            grouped_before = self.agg
            for name, fn in names:
                was_agg, self.agg = self.agg, False
                try:
                    sql = fn(self)
                except Unresolved:
                    sql = marker(name)
                is_agg = self.agg
                self.agg = was_agg or is_agg
                self.annotations[name] = (sql, is_agg)
                if selected:
                    self.annot_selected.append(name)
                    if self.values is not None and self.values and not self.flat:
                        self.values.append((name, sql))        # values() then annotate(): the annotation is selected too
            if self.agg and not grouped_before:
                # values() before an aggregate annotation groups by those values; otherwise by the row
                if self.values is not None:
                    self.group_by = [sql for _, sql in self.values]
                elif self.model.pk is not None:
                    self.group_by = [f"{self.root}.{self.model.pk.column}"]
        elif k == "slice":
            lo, hi = d
            # a slice of a slice narrows the first
            if self.lo is None and self.hi is None:
                self.lo, self.hi = lo, hi
            else:
                self.lo, self.hi = _add(self.lo, lo), (_add(self.lo, hi) if hi is not None else self.hi)
        elif k == "reverse":
            self.reverse = not self.reverse
        elif k == "none":
            if op.optional:
                self.conditional.append("none() (then no statement is sent)")
            else:
                self.none = True
        elif k == "lock":
            self.lock = d or " FOR UPDATE"
        if op.optional and k in ("values", "only", "defer", "sr", "annot", "slice", "distinct", "pf"):
            self.conditional.append(k)

    # ---- output ------------------------------------------------------------------------------------------------
    def model_columns(self, model: Model | None = None, alias: str | None = None, path: tuple = ()) -> list[str]:
        model = model or self.model
        alias = alias or self.root
        out = []
        for f in model.all_columns():
            own = self._owner_alias(model, alias, path, f)
            sql = f"{own}.{f.column}"
            if sql not in out:
                out.append(sql)
        return out

    def select_list(self) -> list[str]:
        if self.values is not None:
            cols = [sql if not alias or sql.split(".")[-1] == alias else f"{sql} AS {alias}" for alias, sql in self.values]
            if not cols:
                cols = self.model_columns() + [f"{sql} AS {n}" for n, (sql, _) in self.annotations.items() if n in self.annot_selected]
            return cols or ["1"]
        if self.only is not None:
            keep = []
            pk = self.model.pk
            if pk is not None:
                keep.append(f"{self._owner_alias(self.model, self.root, (), pk)}.{pk.column}")
            for p in self.only:
                try:
                    c = self.resolve(p, left=True).sql
                except Unresolved:
                    continue
                if c not in keep:
                    keep.append(c)
            cols = keep
        else:
            cols = self.model_columns()
            if self.defer:
                drop = set()
                for p in self.defer:
                    try:
                        drop.add(self.resolve(p, left=True).sql)
                    except Unresolved:
                        continue
                cols = [c for c in cols if c not in drop]
        for n in self.annot_selected:
            sql, _ = self.annotations[n]
            cols.append(f"{sql} AS {n}")
        for p in self.sr_paths():
            cols += [c for c in p if c not in cols]
        return cols

    def sr_paths(self) -> list[list[str]]:
        """Columns of every select_related() target, adding the joins."""
        out = []
        paths = list(self.sr)
        if self.sr_all:
            paths += [f.name for f in self.model.fields.values() if f.kind in ("fk", "o2o") and not f.null and not f.parent_link
                      and f.name not in paths]
        for p in paths:
            model, alias, jpath = self.model, self.root, ()
            ok = True
            for part in p.split("__"):
                f = model.fields.get(part)
                rel = model.reverse.get(part) if f is None else None
                if f is not None and f.kind in ("fk", "o2o") and f.target is not None and f.target.pk is not None and f.target.table:
                    own = self._owner_alias(model, alias, jpath, f)
                    jpath = jpath + (part,)
                    alias = self.join(jpath, f.target.table, f"{own}.{f.column}", f.target.pk.column, left=f.null or self._has_left(jpath[:-1]))
                    model = f.target
                elif rel is not None and rel.kind == "rev_o2o" and model.pk is not None and rel.model.table:
                    jpath = jpath + (part,)
                    alias = self.join(jpath, rel.model.table, f"{alias}.{model.pk.column}", rel.field.column, left=True)
                    model = rel.model
                else:
                    ok = False
                    self.unresolved.append(f"select_related({p})")
                    break
                out.append(self.model_columns(model, alias, jpath))
            if not ok:
                continue
        return out

    def _has_left(self, path: tuple) -> bool:
        j = self.joins.get(path)
        return j is not None and j[2].startswith("LEFT")

    def where_sql(self, extra: list[str] | None = None) -> str:
        parts = list(extra or []) + self.where
        if self.none:
            parts = ["1 = 0"] + parts
        return " WHERE " + " AND ".join(_paren(p) for p in parts) if parts else ""

    def order_sql(self, default: bool = True, force_pk: bool = False, flip: bool = False) -> str:
        items = self.order
        if items is None and default and self.group_by is None:
            items = []
            for name in self.model.ordering:
                desc = name.startswith("-")
                try:
                    c = self.resolve(name.lstrip("-+"), left=True).sql
                except Unresolved:
                    continue
                items.append(c + (" DESC" if desc else " ASC"))
        items = list(items or [])
        if not items and force_pk and self.model.pk is not None:
            items = [f"{self._owner_alias(self.model, self.root, (), self.model.pk)}.{self.model.pk.column} ASC"]
        if flip != self.reverse:
            items = [_flip(x) for x in items]
        if self.order_optional:
            alt = ", ".join(unmark(x) for x in self.order_optional)
            if items:
                return " ORDER BY " + marker(f"one of: {', '.join(unmark(x) for x in items)} | {alt}")
            return " ORDER BY " + marker("optional: " + alt)
        return " ORDER BY " + ", ".join(items) if items else ""

    def limit_sql(self) -> str:
        out = ""
        if self.hi is not None:
            out += f" LIMIT {_sub(self.hi, self.lo)}"
        if self.lo is not None and self.lo != "0":
            out += f" OFFSET {self.lo}"
        return out

    def select(self, *, cols: list[str] | None = None, limit: str | None = None, order: bool = True, force_pk: bool = False,
               flip: bool = False, extra_where: list[str] | None = None, lock: bool = True) -> str:
        cols = cols if cols is not None else self.select_list()
        order_sql = self.order_sql(force_pk=force_pk, flip=flip) if order else ""
        head = "SELECT "
        if self.distinct:
            head += "DISTINCT " + (f"ON ({', '.join(self.distinct_on)}) " if self.distinct_on else "")
        sql = head + ", ".join(cols) + " FROM " + self._from(self.model.table, self.root) + self.joins_sql() + self.where_sql(extra_where)
        if self.group_by:
            sql += " GROUP BY " + ", ".join(dict.fromkeys(self.group_by))
        if self.having:
            sql += " HAVING " + " AND ".join(_paren(p) for p in self.having)
        sql += order_sql
        sql += f" LIMIT {limit}" + (f" OFFSET {self.lo}" if self.lo not in (None, "0") else "") if limit is not None else self.limit_sql()
        if lock and self.lock:
            sql += self.lock
        return sql

    @property
    def needs_subquery(self) -> bool:
        return bool(self.distinct or self.group_by or self.lo is not None or self.hi is not None)

    def count(self) -> str:
        if self.needs_subquery:
            return f"SELECT COUNT(*) FROM ({self.select(order=False, lock=False)}) subquery"
        return "SELECT COUNT(*) FROM " + self._from(self.model.table, self.root) + self.joins_sql() + self.where_sql()

    def exists(self) -> str:
        sql = "SELECT 1 AS a FROM " + self._from(self.model.table, self.root) + self.joins_sql() + self.where_sql()
        if self.group_by:
            sql += " GROUP BY " + ", ".join(dict.fromkeys(self.group_by))
        if self.having:
            sql += " HAVING " + " AND ".join(_paren(p) for p in self.having)
        return sql + " LIMIT 1"

    def pk_sql(self) -> str:
        pk = self.model.pk
        return f"{self._owner_alias(self.model, self.root, (), pk)}.{pk.column}" if pk is not None else f"{self.root}.id"

    def filtered_write(self, head: str) -> str:
        """UPDATE / DELETE: a plain WHERE on the table, or `pk IN (SELECT ...)` when the filter spans joins."""
        t = self.model.table
        if self.joins or self.needs_subquery:
            inner = self.select(cols=[self.pk_sql()], order=bool(self.hi is not None), lock=False)
            return f"{head} WHERE {t}.{self.model.pk.column if self.model.pk else 'id'} IN ({inner})"
        return head + self.where_sql()


def _is_lookup_tail(rest: list, target: Model | None = None) -> bool:
    """True when what follows a field in a path is transforms and a lookup, not another field."""
    if not rest:
        return True
    first = rest[0]
    if target is not None and (first in target.fields or first == "pk" or first in target.reverse_query or first in target.reverse
                               or (first.endswith("_id") and first[:-3] in target.fields)):
        return False
    return first in LOOKUPS or first in TRANSFORMS


def _paren(sql: str) -> str:
    return f"({sql})" if " OR " in sql and not (sql.startswith("(") and sql.endswith(")") and _balanced(sql)) \
        and not sql.startswith("«") else sql


def _balanced(sql: str) -> bool:
    depth = 0
    for i, c in enumerate(sql):
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0 and i != len(sql) - 1:
                return False
    return depth == 0


def _flip(item: str) -> str:
    if item.startswith("«"):
        return item
    for a, b in ((" DESC NULLS LAST", " ASC NULLS FIRST"), (" ASC NULLS FIRST", " DESC NULLS LAST"),
                 (" DESC NULLS FIRST", " ASC NULLS LAST"), (" ASC NULLS LAST", " DESC NULLS FIRST")):
        if item.endswith(a):
            return item[: -len(a)] + b
    if item.endswith(" DESC"):
        return item[:-5] + " ASC"
    if item.endswith(" ASC"):
        return item[:-4] + " DESC"
    return item + " DESC"


def _isint(x) -> bool:
    return isinstance(x, str) and x.isdigit()


def _add(a, b):
    if a is None:
        return b
    if b is None:
        return a
    if _isint(a) and _isint(b):
        return str(int(a) + int(b))
    return marker(f"{unmark(a)} + {unmark(b)}")


def _sub(hi, lo):
    if lo is None or lo == "0":
        return hi
    if _isint(hi) and _isint(lo):
        return str(max(int(hi) - int(lo), 0))
    return marker(f"{unmark(hi)} - {unmark(lo)}")


def lit(value) -> str | None:
    return sql_literal(value)
