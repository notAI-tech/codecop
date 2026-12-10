"""The words of a resultset fix per language and library (Python's stay in the kind's FIX), the runtime the shared
set-aside rules are asked with, and what the proof says about the client that read the generated rows."""

from __future__ import annotations

RUNTIME = {"python": "python", "typescript": "node"}
FIXES = {
    "typescript": {
        "": {"count": "count in the database (SELECT count(*): .count() / .getCount())", "first": "add LIMIT 1 (take: 1 / .limit(1) / findOne)",
             "slice": "add LIMIT {n} (take: {n} / .limit({n}))",
             "loop": "read in batches (a cursor or a stream: .stream(), pg-cursor / pg-query-stream, keyset pages) instead of one array"},
        "typeorm": {"count": "count in the database (repository.count(...) / qb.getCount())",
                    "first": "add LIMIT 1 (findOne(...) / qb.limit(1).getOne())", "slice": "add LIMIT {n} (take: {n} / qb.limit({n}))",
                    "loop": "read as a stream (qb.stream()) or in keyset pages instead of one array"},
        "sequelize": {"count": "count in the database (Model.count({{ where }}))", "first": "add LIMIT 1 (Model.findOne(...))",
                      "slice": "add LIMIT {n} (limit: {n})"},
        "prisma": {"count": "count in the database (.count({{ where }}))", "first": "add LIMIT 1 (findFirst / take: 1)",
                   "slice": "add LIMIT {n} (take: {n})"},
    },
    "go": {
        "": {"count": "count in the database (SELECT count(*))", "first": "add LIMIT 1", "slice": "add LIMIT {n}",
             "loop": "read row by row (rows.Next() over the open cursor) instead of collecting a slice first"},
        "gorm": {"count": "count in the database (db.Model(&T{{}}).Where(...).Count(&n))", "first": "add LIMIT 1 (.First(&row) / .Limit(1))",
                 "slice": "add LIMIT {n} (.Limit({n}))", "loop": "read in batches (.FindInBatches(&rows, size, fn)) or row by row (.Rows())"},
        "ent": {"count": "count in the database (.Count(ctx))", "first": "add LIMIT 1 (.First(ctx))", "slice": "add LIMIT {n} (.Limit({n}))"},
        "bun": {"count": "count in the database (.Count(ctx))", "first": "add LIMIT 1 (.Limit(1))", "slice": "add LIMIT {n} (.Limit({n}))"},
    },
    "java": {
        "": {"count": "count in the database (SELECT count(*))", "first": "add LIMIT 1", "slice": "add LIMIT {n}",
             "loop": "read as a stream with a fetch size (a cursor) instead of one list"},
        "spring-data": {"count": "count in the database (repository.count() / a countBy... method)",
                        "first": "add LIMIT 1 (a findFirstBy... method / PageRequest.of(0, 1))", "slice": "add LIMIT {n} (PageRequest.of(0, {n}))",
                        "loop": "read as a Stream<T> in a read-only transaction (or in pages) instead of one list"},
        "jpa": {"count": "count in the database (select count(e) ... getSingleResult())", "first": "add LIMIT 1 (setMaxResults(1))",
                "slice": "add LIMIT {n} (setMaxResults({n}))", "loop": "read as a stream (getResultStream() with a fetch size) instead of one list"},
        "jooq": {"count": "count in the database (ctx.fetchCount(...))", "first": "add LIMIT 1 (.limit(1).fetchOne())",
                 "slice": "add LIMIT {n} (.limit({n}))", "loop": "read lazily (.fetchLazy() / .fetchStream() with a fetch size)"},
    },
    "rust": {
        "": {"count": "count in the database (SELECT count(*))", "first": "add LIMIT 1", "slice": "add LIMIT {n}",
             "loop": "read as a stream instead of one Vec"},
        "sqlx": {"count": "count in the database (SELECT count(*) with fetch_one / query_scalar)", "first": "add LIMIT 1 (fetch_optional)",
                 "slice": "add LIMIT {n}", "loop": "read as a stream (.fetch(..) with try_next) instead of fetch_all"},
        "rusqlite": {"count": "count in the database (SELECT count(*) with query_row)", "first": "add LIMIT 1 (query_row with .optional())",
                     "slice": "add LIMIT {n}", "loop": "walk the rows of query_map as they are read instead of collecting a Vec"},
        "diesel": {"count": "count in the database (.count().get_result(conn))", "first": "add LIMIT 1 (.first(conn))",
                   "slice": "add LIMIT {n} (.limit({n}))"},
        "seaorm": {"count": "count in the database (.count(db))", "first": "add LIMIT 1 (.one(db))", "slice": "add LIMIT {n} (.limit({n}))",
                   "loop": "read as a stream (.stream(db)) or in pages (.paginate(db, n)) instead of .all(db)"},
    },
}


def runtime(language) -> str:
    """The runtime the calls kind's set-aside rules know: only Node code needs a traced server entry (it may be a browser's)."""
    return RUNTIME.get(str(language or ""), str(language or "") or "node")


def fix(language, shape, kind) -> str:
    """The fix's words for a use ('' : the kind's own, Python's)."""
    by = FIXES.get(str(language or "")) or {}
    return (by.get(str(shape or "")) or {}).get(kind) or (by.get("") or {}).get(kind) or ""


def client_note(language) -> str:
    if str(language or "") in ("", "python"):
        return ""
    return "; read by CodeCop's Python client: the rows and bytes received are the engine's, the memory is that client's, not this runtime's"
