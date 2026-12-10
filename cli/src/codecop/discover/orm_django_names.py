"""Django model instances told by their name and a declaration, where no assignment says what a name holds.

`voucher.codes.exists()`, `instance.page_type.attributepage.filter(...)`, `request.profile.save()`,
`checkout.payments.all()`: the receiver is a parameter, an attribute of a request or of a hook's argument, or a
foreign key hop, so the walker (orm_django.Walker) has no value for it. Django code names such a receiver after its
model or after the relation that leads to it. A receiver is taken as one row of a model when both hold:
- its last name (`voucher`, `request.profile` -> `profile`), or that name with leading words dropped
  (`current_user` -> `user`, `new_checkout` -> `checkout`), is the snake_case name of a model of the project, or the
  name of a foreign key / one-to-one field whose declarations all point at one model (`page_type` -> PageType);
- what follows is something that model declares: a relation (a field or a reverse accessor), or a method an instance
  has (`save`, `delete`, `refresh_from_db`, a method defined on the model class).
The declaration is the evidence: a plain object or list (`rows.count()`, `data.items`) has none behind it and is
never typed. The row is LOW confidence (guessed, not proven by an assignment).

Also here: the statements a related manager's own methods send (`obj.tags.add(t)`, `.remove`, `.set`, `.clear`).
"""

from __future__ import annotations

import re

from .orm_django_models import DjangoIndex, Field, Model
from .orm_py import marker

# methods every model instance has that send a statement
INSTANCE_SQL = {"save", "asave", "delete", "adelete", "refresh_from_db", "arefresh_from_db"}
# names that say nothing about a model even when one is called so (`Group`, `Item`, `Data` models do exist)
_TOO_PLAIN = {"self", "cls", "obj", "instance", "item", "data", "value", "result", "row", "object", "node", "root", "info",
              "kwargs", "args", "context", "ctx", "form", "serializer", "response", "request", "event", "message", "payload",
              "config", "settings", "options", "params", "query", "cache", "file", "client", "session", "connection"}


def snake(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", name).lower()


class Names:
    def __init__(self, index: DjangoIndex):
        self.by_snake: dict[str, list[Model]] = {}
        by_field: dict[str, set] = {}
        models = [m for m in index.models if m.table and not m.abstract and not (m.cls is not None and m.cls.mod.is_test)]
        if index.auth_user is not None and index.auth_user not in models:
            models.append(index.auth_user)
        for m in models:
            self.by_snake.setdefault(snake(m.name), []).append(m)
            for f in m.fields.values():
                if f.kind in ("fk", "o2o") and f.target is not None and f.target.table:
                    by_field.setdefault(f.name, set()).add(f.target)
        # a relation's name stands for its target only when every declaration under that name points at one model
        self.by_field = {n: next(iter(t)) for n, t in by_field.items() if len(t) == 1}

    def candidates(self, name: str) -> list[Model]:
        if not name or name in _TOO_PLAIN or name.startswith("_") and name.lstrip("_") in _TOO_PLAIN:
            return []
        name = name.lstrip("_")
        for tail in ("_instance", "_obj", "_object"):      # `address_instance` -> `address`
            if name.endswith(tail) and len(name) > len(tail):
                name = name[: -len(tail)]
        out: list[Model] = []
        if name in self.by_field:
            out.append(self.by_field[name])
        parts = name.split("_")
        for i in range(len(parts)):
            tail = "_".join(parts[i:])
            if i and tail in _TOO_PLAIN:
                break
            for m in self.by_snake.get(tail, ()):
                if m not in out:
                    out.append(m)
            if out:
                break
        return out

    def model_for(self, receiver: str, declares) -> Model | None:
        """The one model the receiver's name tells that declares what follows (`declares(model) -> bool`)."""
        last = receiver.split(".")[-1]
        got = [m for m in self.candidates(last) if declares(m)]
        tables = {m.table for m in got}
        return got[0] if len(tables) == 1 else None


def declares_attr(m: Model, attr: str) -> bool:
    f = m.fields.get(attr)
    if f is not None:
        return f.is_rel
    return attr in m.reverse


def declares_method(project, m: Model, method: str) -> bool:
    if method in INSTANCE_SQL:
        return m.pk is not None
    return m.cls is not None and project.find_method(m.cls, method) is not None


# ---- a related manager's own methods ---------------------------------------------------------------------------------
def related_write(owner: Model, attr: str, method: str, who: str, args: str) -> list[tuple[str, str, str]]:
    """[(sql, operation, note)] that `owner_row.<attr>.<method>(args)` sends, or [] when the relation is not known."""
    method = method[1:] if method.startswith("a") and method[1:] in ("add", "remove", "clear", "set") else method
    who_pk = marker(f"{who}.pk")
    f: Field | None = owner.fields.get(attr)
    if f is not None and f.kind == "m2m" and f.m2m_table and f.m2m_from and f.m2m_to:
        t, a, b = f.m2m_table, f.m2m_from, f.m2m_to
    else:
        rel = owner.reverse.get(attr)
        if rel is None:
            return []
        f2 = rel.field
        if rel.kind == "rev_m2m" and f2.m2m_table and f2.m2m_from and f2.m2m_to:
            t, a, b = f2.m2m_table, f2.m2m_to, f2.m2m_from
        elif rel.kind == "rev_fk" and rel.model.table and rel.model.pk is not None:
            far, col, pk = rel.model.table, f2.column, rel.model.pk.column
            if method == "add":
                return [(f"UPDATE {far} SET {col} = {who_pk} WHERE {far}.{pk} IN ({marker(args)})", "update", "")]
            if method in ("remove", "clear") and f2.null:
                cond = f" AND {far}.{pk} IN ({marker(args)})" if method == "remove" else ""
                return [(f"UPDATE {far} SET {col} = NULL WHERE {far}.{col} = {who_pk}{cond}", "update", "")]
            if method == "set" and f2.null:
                return [(f"SELECT {far}.{pk} FROM {far} WHERE {far}.{col} = {who_pk}", "select", "set(): the rows linked now"),
                        (f"UPDATE {far} SET {col} = NULL WHERE {far}.{col} = {who_pk} AND {far}.{pk} IN ({marker('rows no longer in ' + args)})",
                         "update", "set(): rows left out are unlinked"),
                        (f"UPDATE {far} SET {col} = {who_pk} WHERE {far}.{pk} IN ({marker('rows new in ' + args)})", "update",
                         "set(): rows added are linked")]
            return []
        else:
            return []
    if method == "add":
        return [(f"SELECT {t}.{b} FROM {t} WHERE {t}.{a} = {who_pk} AND {t}.{b} IN ({marker(args)})", "select",
                 "add(): Django reads the links that exist first"),
                (f"INSERT INTO {t} ({a}, {b}) VALUES ({who_pk}, {marker('each of ' + args)})", "insert", "")]
    if method == "remove":
        return [(f"DELETE FROM {t} WHERE {t}.{a} = {who_pk} AND {t}.{b} IN ({marker(args)})", "delete", "")]
    if method == "clear":
        return [(f"DELETE FROM {t} WHERE {t}.{a} = {who_pk}", "delete", "")]
    if method == "set":
        return [(f"SELECT {t}.{b} FROM {t} WHERE {t}.{a} = {who_pk}", "select", "set(): the links that exist now"),
                (f"DELETE FROM {t} WHERE {t}.{a} = {who_pk} AND {t}.{b} IN ({marker('links no longer in ' + args)})", "delete", ""),
                (f"INSERT INTO {t} ({a}, {b}) VALUES ({who_pk}, {marker('each new in ' + args)})", "insert", "")]
    return []
