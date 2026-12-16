"""Resolve SQLite views to physical load dependencies. Keep the SELECT and the view bodies intact."""

from __future__ import annotations

import re
from pathlib import PurePosixPath

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope

from .engines.pg_ddl import split_statements

_CREATE = re.compile(r'^CREATE\s+VIEW\s+(?:IF\s+NOT\s+EXISTS\s+)?([`"\[\]\w]+)(?=\s|\()', re.I)
_DROP = re.compile(r'^DROP\s+VIEW\s+(?:IF\s+EXISTS\s+)?([`"\[\]\w]+)\s*$', re.I)


def events(path: str, text: str) -> list[dict]:
    """Only standalone DDL. Never turn examples in host-language comments or strings into executable SQL."""
    result = []
    pos = 0
    # Migration tools often put rollback SQL after the forward migration in the same file.
    text = re.split(r"(?im)^\s*--\s*(?:\+goose\s+|\+migrate\s+|migrate:|\+dbmate\s+)down\b", text, 1)[0]
    for stmt in split_statements(text):
        match = _CREATE.match(stmt) or _DROP.match(stmt)
        if not match:
            continue
        name = match[1].strip('"`[]')
        offset = text.find(match[0], pos)
        if offset >= 0:
            pos = offset + len(match[0])
        item = {"name": name, "at": f"{path}:{text.count(chr(10), 0, pos) + 1}", "materialized": False}
        if match.re is _DROP:
            item["dropped"] = True
        else:
            item["create_sql"] = stmt
        result.append(item)
    return result


def latest(views: list[dict], changes: list[dict]) -> list[dict]:
    """Follow ordered migrations, retaining dropped names so usage inference won't invent a replacement table."""
    by_name = {v["name"].split(".")[-1].lower(): v for v in views}
    groups: dict[str, list] = {}
    for change in changes:
        groups.setdefault(change["name"].lower(), []).append(change)
    for name, group in groups.items():
        paths = {PurePosixPath(v["at"].rsplit(":", 1)[0]) for v in group}
        if len(paths) > 1:
            # A lexical sort of e.g. 9.sql and 10.sql, or two unrelated projects, has no reliable meaning.
            numbers = {p: re.match(r"[Vv]?(\d{1,24})(?!\d)", p.name) for p in paths}
            if (len({p.parent for p in paths}) != 1 or
                    len({int(m[1]) for m in numbers.values() if m}) != len(paths)):
                by_name[name] = {k: v for k, v in group[-1].items() if k in ("name", "at", "materialized")}
                continue
            group.sort(key=lambda v: int(numbers[PurePosixPath(v["at"].rsplit(":", 1)[0])][1]))
        current = group[0]
        for change in group[1:]:
            if not current.get("dropped") and re.match(r"CREATE\s+VIEW\s+IF\s+NOT\s+EXISTS\b", change.get("create_sql", ""), re.I):
                continue
            current = change
        by_name[name] = current
    return list(by_name.values())


def _sources(view: dict) -> list[str] | None:
    """Physical references, including nested SELECTs but excluding local CTE names and table functions."""
    sql = view.get("create_sql")
    if not sql or view.get("materialized") or len(sql) > 65536:
        return None
    try:
        parsed = sqlglot.parse(sql, read="sqlite")
        if len(parsed) != 1 or not isinstance(parsed[0], exp.Create):
            return None
        tree = parsed[0]
        if tree.kind != "VIEW" or not isinstance(tree.expression, exp.Query):
            return None
        target = tree.this.this if isinstance(tree.this, exp.Schema) else tree.this
        if not isinstance(target, exp.Table) or target.db or target.name.lower() != view["name"].lower():
            return None
        names = {}
        for scope in traverse_scope(tree.expression):
            for _, source in scope.selected_sources.values():
                if isinstance(source, exp.Table) and isinstance(source.this, exp.Identifier):
                    if source.db and source.db.lower() != "main":
                        return None
                    names[source.name.lower()] = None
        return list(names)
    except (sqlglot.errors.SqlglotError, IndexError, TypeError, RecursionError, ValueError, AttributeError):
        return None


def scripted(definitions) -> dict[str, dict]:
    """Views already included by the ranker, attached to the definition that actually installs them."""
    result = {}
    for d in definitions:
        sql = d.get("create_sql") or ""
        if "view" not in sql.lower():
            continue
        for view in events("rank", sql):
            if view.get("create_sql"):
                result.setdefault(view["name"].lower(), dict(view, owner=d["name"].split(".")[-1].strip('"`[]').lower()))
    return result


class ViewGraph:
    def __init__(self, views: list[dict], loaded: dict, tables: set[str]):
        nodes = {v["name"].split(".")[-1].lower(): v for v in views}
        nodes.update(scripted(loaded.values()))
        self.views = {k: v for k, v in nodes.items() if k not in tables and k not in loaded}
        self.sources = {k: _sources(v) for k, v in self.views.items()}

    def resolve(self, names: list[str]) -> tuple[list[str], list[str]] | None:
        bases, order, visiting = {}, {}, set()

        def visit(name):
            if name not in self.views:
                bases[name] = None
                return True
            if name in order:
                return True
            if not self.sources[name] or name in visiting or len(visiting) >= 32:
                return False
            visiting.add(name)
            for child in self.sources[name]:
                if not visit(child):
                    return False
            visiting.remove(name)
            owner = self.views[name].get("owner")
            if owner:
                bases[owner] = None
            order[name] = None
            return True

        if all(visit(n) for n in names):
            return list(bases), list(order)
        return None

    def attach(self, order: list[str], defs: dict) -> None:
        """SQLite can create a view before other tables exist. Use a stable owner across load groups."""
        for name in order:
            view = self.views[name]
            if view.get("owner"):
                continue
            owner = self.resolve([name])[0][0]
            d = defs[owner]
            if name not in d.get("sqlite_views", []):
                d.setdefault("sqlite_views", []).append(name)
                d["create_sql"] = d["create_sql"].rstrip("; \n") + ";\n" + view["create_sql"] + ";"

def merge_scripts(best: str, others: list[str]) -> tuple[str, list[str]]:
    """Keep compatible views discovered in separate batches for the same underlying table."""
    if not any("view" in sql.lower() for sql in others):
        return best, []
    have = {v["name"].lower() for v in events("rank", best)}
    additions: dict[str, set[str]] = {}
    for sql in others:
        for v in events("rank", sql):
            name = v["name"].lower()
            if name not in have and _sources(v):
                additions.setdefault(name, set()).add(v["create_sql"])
    notes = []
    for name, bodies in additions.items():
        if len(bodies) == 1:
            best = best.rstrip("; \n") + ";\n" + next(iter(bodies)) + ";"
            notes.append("view " + name)
    return best, notes
