"""ActiveRecord association chains on a receiver whose model is told by Rails conventions, not by an assignment.

`account.posts.find_by(slug: x)`, `@customer.orders.recent.where(...)`, `order.items.sum(:price_cents)`,
`order.customer.addresses.includes(...).each`: the receiver is a parameter, a block variable, an attribute reader or
an instance variable, so `ruby._var_bases` cannot bind it. ActiveRecord code names such a receiver after its model
(`account`, `current_account`, `@order`, `previous_order`). A receiver is taken as one record of a
model when both hold:
- its name, or the name with leading words dropped (`current_account` -> `account`), is singular and
  classifies to a model of the application (`Account`, or the one model of that name in any namespace);
- the next method is an association that model declares (`has_many :posts`), reached through zero or more
  belongs_to / has_one readers (`order.customer.addresses`), and something follows the association (a query method,
  a scope, a terminal; `.name` after a belongs_to stays untranslated and gives no site).
Inside a model's instance method, a bare association name (`items.where(...)`) or `self.items` is the record's own.
The evidence is the declaration, never the names of one application: a plain array (`items.each`, `rows.count`) has
no association behind it and gives no site.

`has_many :through` (one level, both hops plain) is joined as ActiveRecord does: the target joined to the middle table,
the condition on the middle table's owner key.
"""

from __future__ import annotations

from .orm_rb_activerecord import Assoc, Model, classify, singularize, txt, underscore

IDENTS = ("identifier", "instance_variable")


def _models_named(tr, cls: str, nesting: list[str]) -> list[Model]:
    m = tr.models.model(cls, nesting)
    if m is not None:
        return [m]
    idx = getattr(tr, "_by_short", None)
    if idx is None:
        idx = {}
        for name, x in tr.models.by_name.items():
            if tr.models.is_model(x):
                idx.setdefault(name.split("::")[-1], []).append(x)
        tr._by_short = idx
    got = idx.get(cls, [])
    return got if len(got) == 1 else []


def assoc_target(tr, name: str) -> Model | None:
    """The model every association declared under `name` points to (`has_many :applied_cards, class_name: "Card"`),
    when they agree on one."""
    idx = getattr(tr, "_by_assoc", None)
    if idx is None:
        idx = {}
        for x in list(tr.models.by_name.values()):
            for a in x.assocs.values():
                if a.polymorphic:
                    continue
                t = tr.models.assoc_model(x, a)
                if t is None and a.through and not a.class_name:
                    continue
                idx.setdefault(a.name, set()).add(t.name if t is not None else "")
        tr._by_assoc = idx
    got = idx.get(name, set())
    if len(got) != 1 or "" in got:
        return None
    return tr.models.by_name.get(next(iter(got)))


def name_models(name: str, tr, nesting: list[str]) -> list[Model]:
    """Models a receiver named `name` may hold one record of: the target of the associations declared under that name,
    then the name as a model, the full name first (`current_account`, then `account`). A plural name holds
    no single record."""
    parts = [p for p in name.lstrip("@").split("_") if p]
    out: list[Model] = []
    t = assoc_target(tr, name.lstrip("@"))
    if t is not None and singularize(name.lstrip("@")) == name.lstrip("@"):
        out.append(t)
    for i in range(len(parts)):
        cand = "_".join(parts[i:])
        if not cand[:1].isalpha() or singularize(cand) != cand:
            continue
        for m in _models_named(tr, classify(cand), nesting):
            if m not in out:
                out.append(m)
    return out


def _is_local(ident) -> bool:
    """`name` is a parameter, block parameter or assigned local of the method/block around `ident`."""
    name = txt(ident)
    n = ident.parent
    while n is not None and n.type not in ("class", "module", "program"):
        if n.type in ("method", "singleton_method", "block", "do_block", "lambda"):
            for c in n.named_children:
                if c.type in ("method_parameters", "block_parameters", "lambda_parameters", "parameters"):
                    if name in {txt(x.child_by_field_name("name") or x) for x in c.named_children}:
                        return True
        if n.type in ("method", "singleton_method"):
            stack = [n]
            while stack:
                x = stack.pop()
                if x.start_byte >= ident.start_byte:
                    continue
                if x.type in ("assignment", "operator_assignment"):
                    left = x.child_by_field_name("left")
                    if left is not None and left.type == "identifier" and txt(left) == name:
                        return True
                stack.extend(x.named_children)
            return False
        n = n.parent
    return False


def _instance_model(tr, node):
    """The model whose instance method holds `node`, or None."""
    n = node.parent
    while n is not None:
        if n.type == "singleton_method" or n.type == "singleton_class" or n.type == "lambda":
            return None
        if n.type == "call" and txt(n.child_by_field_name("method")) in ("scope", "default_scope", "class_methods"):
            return None
        if n.type in ("class", "module"):
            from .ruby import _nesting
            from .orm_rb_activerecord import const_text
            name = const_text(n.child_by_field_name("name")) or ""
            m = tr.models.lookup(name, _nesting(n))
            if m is None:
                return None
            return m if (tr.models.is_model(m) or m.is_module) else None
        n = n.parent
    return None


def _walk(tr, m: Model, var: str, steps):
    """Follow belongs_to / has_one readers to the association the chain queries: (model, receiver text, steps from that
    association on), or None."""
    cur = m
    for i, (_node, meth, pos, pairs, block) in enumerate(steps):
        a = tr.models.assoc(cur, meth)
        if a is None or pos or pairs or block is not None or i + 1 >= len(steps):
            return None
        nxt = steps[i + 1][1]
        if a.kind in ("belongs_to", "has_one") and not a.polymorphic and not a.through:
            target = tr.models.assoc_model(cur, a)
            if target is not None and tr.models.assoc(target, nxt) is not None:
                cur, var = target, f"{var}.{meth}"
                continue
        return cur, var, list(steps[i:])
    return None


def typed_chain(base, steps, tr, nesting: list[str], node):
    """(model, receiver text, steps) for a chain on a receiver told by its name or by the model around it."""
    if not steps:
        return None
    if base is not None and base.type == "self":
        m = _instance_model(tr, node)
        return _walk(tr, m, "self", steps) if m is not None else None
    if base is None or base.type not in IDENTS:
        return None
    name = txt(base)
    if base.type == "identifier" and not _is_local(base):
        m = _instance_model(tr, node)
        if m is not None and tr.models.assoc(m, name) is not None:
            got = _walk(tr, m, "self", [(base, name, [], [], None)] + list(steps))
            if got is not None:
                return got
    for m in name_models(name, tr, nesting):
        got = _walk(tr, m, name, steps)
        if got is not None:
            return got
    return None


def owner_condition(tr, m: Model, a: Assoc, var: str, table: str) -> list[str] | None:
    """The conditions on `table` (the table of association a's target) that tie it to the record `var` of model m."""
    if a.polymorphic or a.through or a.kind == "habtm":
        return None
    if a.kind == "belongs_to":
        return [f"{tr.col(table, a.primary_key or 'id')} = «{var}.{a.foreign_key or a.name + '_id'}»"]
    if a.as_:
        return [f"{tr.col(table, a.foreign_key or a.as_ + '_id')} = «{var}.id»",
                f"{tr.col(table, a.as_ + '_type')} = '{tr.models.base(m).name}'"]
    fk = a.foreign_key or underscore(tr.models.base(m).name.split("::")[-1]) + "_id"
    return [f"{tr.col(table, fk)} = «{var}.{a.primary_key or 'id'}»"]


def through_parts(tr, m: Model, a: Assoc, var: str):
    """(target model, conditions, joins) of `var.a` for a has_many / has_one :through whose two hops are plain."""
    mid_a = tr.models.assoc(m, a.through)
    mid = tr.models.assoc_model(m, mid_a) if mid_a is not None else None
    if mid is None:
        return None
    src = a.source or a.name
    s = tr.models.assoc(mid, src) or tr.models.assoc(mid, singularize(src)) or tr.models.assoc(mid, src + "s")
    target = tr.models.assoc_model(mid, s) if s is not None and not (s.polymorphic or s.through or s.kind == "habtm") else None
    if target is None:
        return None
    mt, tt = tr.models.table(mid), tr.models.table(target)
    if mt == tt:
        return None
    cond = owner_condition(tr, m, mid_a, var, mt)
    if cond is None:
        return None
    if s.kind == "belongs_to":
        on = f"{tr.col(tt, s.primary_key or 'id')} = {tr.col(mt, s.foreign_key or s.name + '_id')}"
    elif s.as_:
        on = (f"{tr.col(tt, s.foreign_key or s.as_ + '_id')} = {tr.col(mt, 'id')} AND "
              f"{tr.col(tt, s.as_ + '_type')} = '{tr.models.base(mid).name}'")
    else:
        fk = s.foreign_key or underscore(tr.models.base(mid).name.split("::")[-1]) + "_id"
        on = f"{tr.col(tt, fk)} = {tr.col(mt, s.primary_key or 'id')}"
    return target, cond, [f"INNER JOIN {tr.q(mt)} ON {on}"]


# ---- a record or a relation told by the receiver's name alone -------------------------------------------------------
# instance methods of a record that send a statement (`ruby._instance_followup` renders them)
RECORD_WRITES = {"update", "update!", "update_columns", "update_column", "update_attribute", "destroy", "destroy!", "delete",
                 "touch", "increment!", "decrement!", "reload", "lock!", "with_lock", "save", "save!", "discard",
                 "discard!", "undiscard", "undiscard!"}
# methods a relation has and a plain Array / Hash / Enumerable has not
RELATION_ONLY = {"where", "rewhere", "find_by", "find_by!", "exists?", "find_each", "find_in_batches", "in_batches",
                 "update_all", "delete_all", "destroy_all", "includes", "preload", "eager_load", "joins", "left_joins",
                 "left_outer_joins", "order", "reorder", "limit", "offset", "ids", "find_or_create_by",
                 "find_or_create_by!", "find_or_initialize_by", "create_or_find_by", "create_or_find_by!", "lock",
                 "unscope", "unscoped", "distinct", "having", "kept", "with_discarded", "insert_all", "upsert_all",
                 "touch_all", "update_counters", "delete_by", "destroy_by"}


def enum_bang(tr, m: Model, meth: str):
    """`order.shipped!` -> (column, stored value) when `finalized` is an enum value of the model."""
    if not meth.endswith("!"):
        return None
    got = tr.models.find(m, "enum_scopes", meth[:-1])[1]
    return (got[0], got[1]) if got is not None and not got[2] else None


def typed_record(base, steps, tr, nesting: list[str], node=None):
    """The model of `order.update!(...)`, `order.reload`, `order.shipped!` on a receiver named after it,
    or of `update!(...)` / `self.revoked!` in the model's own instance method."""
    if not steps:
        return None
    meth = steps[0][1]
    if (base is None or base.type == "self") and node is not None:
        m = _instance_model(tr, node)
        if m is not None and not m.is_module and (meth in RECORD_WRITES or enum_bang(tr, m, meth) is not None):
            return m
        return None
    if base.type not in IDENTS:
        return None
    for m in name_models(txt(base), tr, nesting):
        if meth in RECORD_WRITES or enum_bang(tr, m, meth) is not None:
            return m
    return None


def typed_relation(base, steps, tr, nesting: list[str]):
    """The model of `orders.recent.exists?`, `invites.where(...)`: a plural receiver named after a model, and a first
    method only a relation has (a scope of that model, or a relation-only method)."""
    if base is None or base.type not in IDENTS or not steps:
        return None
    name = txt(base).lstrip("@")
    if singularize(name) == name:
        return None
    meth = steps[0][1]
    parts = [p for p in name.split("_") if p]
    t = assoc_target(tr, name)
    cands = [[t]] if t is not None else [_models_named(tr, classify("_".join(parts[i:])), nesting) for i in range(len(parts))]
    for ms in cands:
        for m in ms:
            if meth in RELATION_ONLY or tr.models.find(m, "scopes", meth)[1] is not None \
                    or tr.models.find(m, "enum_scopes", meth)[1] is not None:
                return m
    return None


def built_here(ident) -> bool:
    """`item = order.items.new(...)` / `Model.new` / `.build(...)` earlier in the method: `item.save!` inserts."""
    if ident is None or ident.type not in IDENTS:
        return False
    name = txt(ident)
    n = ident.parent
    while n is not None and n.type not in ("method", "singleton_method", "class", "module", "program"):
        n = n.parent
    if n is None or n.type not in ("method", "singleton_method"):
        return False
    stack = [n]
    while stack:
        x = stack.pop()
        if x.start_byte >= ident.start_byte:
            continue
        if x.type == "assignment":
            left, right = x.child_by_field_name("left"), x.child_by_field_name("right")
            if left is not None and txt(left) == name and right is not None and right.type == "call" \
                    and txt(right.child_by_field_name("method")) in ("new", "build", "build_record"):
                return True
        stack.extend(x.named_children)
    return False
