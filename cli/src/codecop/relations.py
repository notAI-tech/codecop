"""Invariants between tables that the generated data keeps: foreign keys, and columns a row shares with its parent.

Columns are generated one by one, so without this a feed's category belongs to another user and a child's tenant is
not its parent's. An application never writes such rows, and a rewrite that is correct for every row the application
can write (`AND feeds.user_id = c.user_id`) returns different results on them: the equivalence check then rejects a
correct fix.

A relation is

    {table, column, parent, parent_column, same_as_parent: [{column, parent_column}], source, basis}

`table.column` points at an existing row of `parent` (its `parent_column`), and every column in `same_as_parent` has
the value that parent row has ("a feed's user_id is its category's user_id"). Relations come from two places:

  declared   foreign keys in the table definitions (SQLite and PostgreSQL: REFERENCES, FOREIGN KEY, ALTER TABLE ... ADD FOREIGN KEY).
             A composite key (tenant_id, id) -> (tenant_id, id) becomes one relation on the identifying column with the
             other columns as `same_as_parent`.
  profile    `relations` on a profile table: what the agent read from joins, names and the code that writes the rows.
             This is the only source of `same_as_parent` for a single-column key, and the only source on ClickHouse.
             The developer can edit them in profile.json like every other number.

How the sandbox realises one (engines/postgres.py, engines/clickhouse.py, sqlite_state.py), per generated child row:

  1. the row's own generated values are kept when they already agree: the key names an existing parent row and the
     shared columns have that row's values;
  2. otherwise a parent row is chosen among those whose shared column has the child's value (so a pinned tenant keeps
     its share of the child's rows), by a hash of the row number;
  3. when no parent has that value, the child takes the shared values of the parent its key names, or of a parent
     chosen by the hash of the row number.

So the invariant always wins over an independently generated value, and the choice depends only on the row number and
the loaded parent: the same profile gives the same data. Parents are loaded before their children. What could not be
enforced (a parent that failed to build, a cycle, a table that refers to itself) is recorded with the reason, and
after each load the sandbox counts the rows that break each relation and records the count.
"""

from __future__ import annotations

from . import engines

DECLARED = "declared foreign key"
PROFILE = "data profile"


def _key(name: str) -> str:
    return name.replace('"', "").replace("`", "").lower()


def table_columns(definition: dict, engine: str) -> tuple[list[str], list[str]]:
    """(columns, primary key columns) of a definition, as written. Empty when the definition can not be read."""
    sql = definition.get("create_sql") or ""
    if engine == "postgres":
        from .engines.pg_ddl import parse_definition
        t = parse_definition(sql, definition["name"])
        return list(t.columns), next(([c.column for c in ix.columns] for ix in t.indexes if ix.primary), [])
    from .rank import _columns
    cols = _columns(sql, definition.get("name") or "")
    if engine == "sqlite":
        from .engines.pg_ddl import parse_definition
        from .sqlite_state import relation_ddl
        t = parse_definition(relation_ddl(sql), definition["name"])
        return (list(cols[1]) if cols else list(t.columns)), next(([c.column for c in ix.columns] for ix in t.indexes if ix.primary), [])
    return (list(cols[1]) if cols else []), []


def declared(definitions: list[dict], engine: str) -> list[dict]:
    """Relations from the foreign keys the definitions declare. ClickHouse has none."""
    if engine not in ("postgres", "sqlite"):
        return []
    from .engines.pg_ddl import foreign_keys
    eng = engines.get(engine)
    by_key = {_key(eng.canonical_table(d["name"])): d for d in definitions}
    shape = {k: table_columns(d, engine) for k, d in by_key.items()}
    out, seen = [], set()
    for d in definitions:
        sql = d.get("create_sql") or ""
        if engine == "sqlite":
            from .sqlite_state import relation_ddl
            sql = relation_ddl(sql)
        for fk in foreign_keys(sql):
            child = by_key.get(_key(eng.canonical_table(fk["table"])))
            parent = by_key.get(_key(eng.canonical_table(fk["parent"])))
            if engine == "sqlite" and child and not parent:
                out.append({"table": child["name"], "column": fk["columns"][0], "parent": fk["parent"],
                            "parent_column": (fk["parent_columns"] or ["primary key"])[0], "same_as_parent": [],
                            "source": DECLARED, "basis": "FOREIGN KEY in the table definition"})
                continue
            if child is None or parent is None:
                continue                        # the parent is not a sandbox table: nothing to agree with
            pcols = fk["parent_columns"] or shape[_key(eng.canonical_table(parent["name"]))][1]
            if len(pcols) != len(fk["columns"]) or not pcols:
                continue
            pairs = list(zip(fk["columns"], pcols))
            pk = shape[_key(eng.canonical_table(parent["name"]))][1]
            # the identifying column of a composite key: the parent's own id rather than the tenant it repeats
            lead = max(pairs, key=lambda cp: (cp[1] in pk and len(pk) == 1, cp[1].lower() == "id", cp[1].lower().endswith("id")
                                              and not cp[1].lower().startswith(("tenant", "org", "account", "workspace", "project")),
                                              pairs.index(cp)))
            mark = (child["name"], lead[0], parent["name"], lead[1])
            if mark in seen:
                continue
            seen.add(mark)
            out.append({"table": child["name"], "column": lead[0], "parent": parent["name"], "parent_column": lead[1],
                        "same_as_parent": [{"column": c, "parent_column": p} for c, p in pairs if (c, p) != lead],
                        **({"compound": True} if engine == "sqlite" and len(pairs) > 1 else {}),
                        "source": DECLARED, "basis": "FOREIGN KEY in the table definition"})
    return out


def stated(profile: dict | None) -> list[dict]:
    """Relations the profile states (the agent's, or the developer's edit)."""
    out = []
    for t in (profile or {}).get("tables") or []:
        for r in t.get("relations") or []:
            if not (r.get("column") and r.get("parent_table") and r.get("parent_column")):
                continue
            out.append({"table": t["name"], "column": r["column"], "parent": r["parent_table"], "parent_column": r["parent_column"],
                        "same_as_parent": [{"column": s["column"], "parent_column": s["parent_column"]}
                                           for s in r.get("same_as_parent") or [] if s.get("column") and s.get("parent_column")],
                        **({"absent_value": r["absent_value"]} if isinstance(r.get("absent_value"), str) and "\0" not in r["absent_value"] else {}),
                        "source": PROFILE, "basis": r.get("basis") or ""})
    return out


def resolve(rank: dict, profile: dict | None) -> dict:
    """Every relation between the sandbox's tables, checked against the definitions, and the order to load tables in.

    Returns {relations, skipped, order}: `relations` are the ones the sandbox enforces, each with its tables under the
    names the definitions use; `skipped` are relations that can not be enforced, each with `reason`; `order` is every
    definition name, parents before children."""
    engine = rank["engine"]
    eng = engines.get(engine)
    definitions = rank.get("table_definitions") or []
    by_key = {_key(eng.canonical_table(d["name"])): d for d in definitions}
    shape = {k: table_columns(d, engine)[0] for k, d in by_key.items()}

    def column(table_key: str, name: str) -> str | None:
        cols = shape.get(table_key) or []
        return next((c for c in cols if c == name), None) or next((c for c in cols if c.lower() == name.lower()), None)

    merged: dict[tuple, dict] = {}
    skipped: list[dict] = []
    declared_links = declared(definitions, engine)
    if engine == "sqlite" and declared_links:
        from .sqlite_state import complete_keys
        complete_keys(rank, declared_links)
    for r in declared_links + stated(profile):
        ck, pk = _key(eng.canonical_table(r["table"])), _key(eng.canonical_table(r["parent"]))
        if ck not in by_key or pk not in by_key:
            skipped.append({**r, "reason": f"table {r['parent'] if ck in by_key else r['table']} is not one of the sandbox's tables"})
            continue
        col, pcol = column(ck, r["column"]), column(pk, r["parent_column"])
        if shape[ck] and shape[pk] and (col is None or pcol is None):
            skipped.append({**r, "reason": f"column {r['column'] if col is None else r['parent_column']} is not in the table definition"})
            continue
        same = []
        for s in r["same_as_parent"]:
            a, b = column(ck, s["column"]), column(pk, s["parent_column"])
            if (a and b) or not (shape[ck] and shape[pk]):
                same.append({"column": a or s["column"], "parent_column": b or s["parent_column"]})
        rel = {**r, "table": by_key[ck]["name"], "parent": by_key[pk]["name"], "column": col or r["column"],
               "parent_column": pcol or r["parent_column"], "same_as_parent": same}
        if ck == pk:
            skipped.append({**rel, "reason": "the table refers to itself: rows are generated in one pass, so a row's parent is not known yet"})
            continue
        mark = (ck, rel["column"].lower(), pk, rel["parent_column"].lower())
        if mark in merged:
            have = merged[mark]
            names = {s["column"] for s in have["same_as_parent"]}
            have["same_as_parent"] += [s for s in same if s["column"] not in names]
            if rel["source"] not in have["source"]:
                have["source"] += " + " + rel["source"]
            have["basis"] = "; ".join(x for x in (have["basis"], rel["basis"]) if x)
        else:
            merged[mark] = rel
    # one column can follow one parent only; the first relation on a column wins (declared before stated)
    relations, taken = [], set()
    for mark, rel in merged.items():
        if (mark[0], mark[1]) in taken:
            skipped.append({**rel, "reason": f"{rel['column']} already follows another parent"})
            continue
        taken.add((mark[0], mark[1]))
        relations.append(rel)

    # parents before children; a relation that would close a cycle is not enforced
    order, placed, kept = [], set(), []
    parents: dict[str, set[str]] = {}
    for rel in relations:
        child, parent = rel["table"], rel["parent"]
        if _reaches(parents, parent, child):
            skipped.append({**rel, "reason": f"{parent} already depends on {child}: the cycle is cut here"})
            continue
        parents.setdefault(child, set()).add(parent)
        kept.append(rel)

    def place(name: str) -> None:
        if name in placed:
            return
        placed.add(name)
        for p in sorted(parents.get(name, ())):
            place(p)
        order.append(name)

    for d in definitions:
        place(d["name"])
    return {"relations": kept, "skipped": skipped, "order": order}


def _reaches(parents: dict[str, set[str]], start: str, target: str) -> bool:
    stack, seen = [start], set()
    while stack:
        cur = stack.pop()
        if cur == target:
            return True
        if cur in seen:
            continue
        seen.add(cur)
        stack.extend(parents.get(cur, ()))
    return False


def descendants(relations: list[dict], names: set[str]) -> set[str]:
    """`names` and every table that follows one of them: reloading a parent means reloading its children."""
    out = set(names)
    changed = True
    while changed:
        changed = False
        for r in relations:
            if r["parent"] in out and r["table"] not in out:
                out.add(r["table"])
                changed = True
    return out


def row_order(rels: list[dict]) -> list[dict]:
    """The order to apply one table's relations in: a relation whose key column is a shared column of another comes
    first (entries.user_id -> users, then entries.feed_id -> feeds, which shares user_id)."""
    def provides(r: dict) -> bool:
        return any(r["column"] in {s["column"] for s in o["same_as_parent"]} for o in rels if o is not r)
    return sorted(rels, key=lambda r: not provides(r))      # stable: otherwise the order they were given in


def describe(rel: dict) -> str:
    text = f"{rel['table']}.{rel['column']} is a row of {rel['parent']} ({rel['parent_column']})"
    if rel.get("same_as_parent"):
        text += "; " + ", ".join(f"{s['column']} is that row's {s['parent_column']}" for s in rel["same_as_parent"])
    return text
