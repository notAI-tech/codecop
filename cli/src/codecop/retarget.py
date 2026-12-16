"""An engine chosen for the scan (`--engine sqlite`) takes the call sites that can run there although discover placed them
on another engine.

Discover gives every site one engine: the dialect of its text, its handle or package, or else the repository's inferred
engine. A repository that ships one ORM for several databases (a Go query builder with a dialect per database, an ORM
whose dialect is a connection setting) then has every ORM statement on the inferred engine, and a scan of its other
deployment finds nothing. With an explicit engine:

- a statement an ORM of several dialects writes (the text is the ORM's, so it is written in the dialect it is run on)
  moves to the chosen engine, unless its text carries a dialect of its own (basis `sql`);
- a statement that took the repository's engine only because nothing of its own decided (scope `project`) moves too;
- raw SQL stays on its engine except for shared syntax on a store with confirmed alternatives.

Each moved site keeps where it was (`engine_retargeted_from`); whether the chosen engine can run its text is decided later
as for any site (rank.eligible: the engine's skip rules).
"""

from __future__ import annotations

# ORMs and query builders that write the statement for the dialect of the connection they are given (one code base,
# several databases). Not here: libraries whose statements are generated for one engine ahead of time (sqlc) or bound to
# one provider by their schema (Prisma, Drizzle).
MULTI_DIALECT = frozenset({
    "bun", "gorm", "xorm", "ent", "goqu", "squirrel", "sqlbuilder", "xbuilder",
    "sqlalchemy", "django", "peewee", "activerecord", "ecto",
    "knex", "redbean-node", "kysely", "typeorm", "sequelize", "mikro-orm", "objection",
    "diesel", "sea-orm", "seaorm", "hibernate", "jpa",
})
MOVABLE_SCOPES = ("project",)
ROW_ENGINES = frozenset({"postgres", "mysql", "sqlite", "mssql", "oracle"})
FIXED_BASES = ("sql", "receiver")       # the text's own dialect, or a handle typed for one engine


def movable(site: dict, engine: str) -> bool:
    if not site.get("engine") or site["engine"] == engine or site.get("sql") is None:
        return False
    if site["engine"] not in ROW_ENGINES or engine not in ROW_ENGINES:
        return False        # an ORM's statement for a row store is not one for ClickHouse, nor the other way
    if site.get("kind") == "sql_file":
        return False
    if site.get("engine_basis") == "sql" and engine == "sqlite" and site["engine"] == "postgres":
        return engine in (site.get("engine_candidates") or ())
    if site.get("engine_basis") in FIXED_BASES:
        return False
    library = str((site.get("orm") or {}).get("library") or "").lower()
    if library in MULTI_DIALECT:
        return True
    return site.get("engine_scope") in MOVABLE_SCOPES


def retarget(inventory: dict, engine: str) -> dict:
    """Move the movable sites of `inventory` to `engine`, in place. Returns {moved, orm, project, from: {engine: n}}."""
    out = {"moved": 0, "orm": 0, "project": 0, "from": {}}
    for s in inventory.get("call_sites") or []:
        if not movable(s, engine):
            continue
        library = str((s.get("orm") or {}).get("library") or "").lower()
        out["from"][s["engine"]] = out["from"].get(s["engine"], 0) + 1
        out["orm" if library in MULTI_DIALECT else "project"] += 1
        s["engine_retargeted_from"] = s["engine"]
        s["engine"], s["engine_basis"] = engine, "chosen"
        out["moved"] += 1
    return out
