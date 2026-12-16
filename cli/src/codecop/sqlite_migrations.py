"""Materialize the current SQLite schema from ordered, schema-only migrations.

Use native SQLite to resolve column and table renames, generated expressions,
constraints and index lifetimes. Never apply data changes or execute a script.
A bootstrap file and its matching upgrade chain share one schema. Other
migration folders remain independent even when they share table names. A
failed alteration disqualifies that table until a fresh CREATE.
"""

from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from functools import lru_cache

from .discover.schema import _migration_dir, _order_key, is_down_migration

_IDENT = r'(?:\w+|"\w+"|`\w+`|\[\w+\])'
_CREATE = re.compile(rf"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?({_IDENT})\s*\(", re.I)
_ALTER = re.compile(rf"ALTER\s+TABLE\s+({_IDENT})\s+(?:ADD|DROP|RENAME)\b", re.I)
_RENAME = re.compile(rf"ALTER\s+TABLE\s+{_IDENT}\s+RENAME\s+TO\s+({_IDENT})\s*$", re.I)
_DROP = re.compile(rf"DROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?({_IDENT})\s*$", re.I)
_INDEX = re.compile(rf"CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?{_IDENT}\s+ON\s+({_IDENT})\s*\(", re.I)
_DROP_INDEX = re.compile(rf"DROP\s+INDEX\s+(?:IF\s+EXISTS\s+)?{_IDENT}\s*$", re.I)


def group(site: dict) -> str | None:
    path = site.get("file") or ""
    if path.endswith(".rs") and (site.get("sink") or "").startswith("rusqlite_migration::"):
        return path
    if site.get("role") == "migration" and path.endswith(".sql") and not is_down_migration(path):
        return _migration_dir(path)
    return None


def _name(m: re.Match) -> str:
    return m[1].strip('"[]`').lower()


def _bootstrap(at: str) -> bool:
    return at.rsplit(":", 1)[0].rpartition("/")[2].lower() in {"init.sql", "initial.sql", "bootstrap.sql"}


def _store(folder: str) -> str:
    # Strip conventional packaging only. Never pair migrations by a shared
    # top-level directory (a monorepo can have many stores in packages/).
    parts = folder.split("/")
    if parts[-1] in {"migrations", "upgrades", "sql"}:
        parts.pop()
    if parts[-2:] == ["src", "server"]:
        parts = parts[:-2]
    elif parts[-1:] == ["src"]:
        parts.pop()
    return "/".join(parts)


def reconcile(groups: dict[str, list]) -> None:
    """Pair a single bootstrap with a single nearby chain that actually alters it."""
    seeds, upgrades = {}, {}
    for folder, events in groups.items():
        owner = _store(folder)
        if all(_bootstrap(at) for at, _ in events) and len({at.rsplit(":", 1)[0] for at, _ in events}) == 1:
            seeds.setdefault(owner, []).append(folder)
        elif folder.rpartition("/")[2] in {"migrations", "upgrades"}:
            upgrades.setdefault(owner, []).append(folder)
    for owner, folders in seeds.items():
        if len(folders) != 1 or len(upgrades.get(owner, ())) != 1:
            continue
        seed, chain = folders[0], upgrades[owner][0]
        tables = {_name(m) for _, sql in groups[seed] if (m := _CREATE.match(sql))}
        # An independent schema creating the same table is not a continuation.
        extends = False
        for _, sql in sorted(groups[chain], key=lambda e: _order_key(e[0])):
            if (m := _CREATE.match(sql)) and _name(m) in tables:
                break
            if (m := _ALTER.match(sql) or _DROP.match(sql)) and _name(m) in tables:
                extends = True
                if _DROP.match(sql) or _RENAME.match(sql):
                    tables.discard(_name(m))
        else:
            if extends:
                groups[seed] = groups[chain] = groups[seed] + groups[chain]


@lru_cache(maxsize=8)
def _catalog(events: tuple[tuple[str, str], ...]) -> dict:
    sources, failed, retired = {}, set(), set()
    with closing(sqlite3.connect(":memory:")) as db:
        for at, sql in sorted(events, key=lambda e: (not _bootstrap(e[0]), _order_key(e[0]))):
            create, alter, drop, index = (_CREATE.match(sql), _ALTER.match(sql), _DROP.match(sql), _INDEX.match(sql))
            m = create or alter or drop or index
            if not m and not _DROP_INDEX.match(sql):
                continue
            name = _name(m) if m else ""
            try:
                db.execute(sql)
            except sqlite3.Error:
                if name and not index:
                    failed.add(name)
                continue
            if drop:
                if sources.pop(name, None):
                    retired.add(name)
                failed.discard(name)
            elif create:
                sources.setdefault(name, at)
            elif alter and (rename := _RENAME.match(sql)):
                new = _name(rename)
                if name in sources:
                    sources[new] = sources.pop(name)
                    retired.add(name)
                if name in failed:
                    failed.discard(name)
                    failed.add(new)
        result = {name: None for name in retired | (failed & sources.keys())}
        for name, sql in db.execute("SELECT name, sql FROM sqlite_master WHERE type='table'"):
            if name.lower() in sources and name.lower() not in failed:
                result[name.lower()] = (sources[name.lower()], [sql])
        for name, sql in db.execute("SELECT tbl_name, sql FROM sqlite_master WHERE type='index' AND sql IS NOT NULL"):
            if result.get(name.lower()):
                result[name.lower()][1].append(sql)
    return result


def current(events: list[tuple[str, str]], name: str) -> tuple[bool, dict | None]:
    """Distinguish absent from a known prior table we must not recreate."""
    catalog = _catalog(tuple(events))
    entry = catalog.get(name)
    if entry is None:
        return name in catalog, None
    at, statements = entry
    return True, {"name": name, "create_sql": ";\n".join(statements), "inferred": False,
                  "source": "repository", "migration_schema": True,
                  "basis": f"Rebuilt from SQLite migrations starting at {at}."}
