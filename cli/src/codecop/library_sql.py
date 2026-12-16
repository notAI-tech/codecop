"""Attach representative library traces to reviewed sites. Never run SQL supplied by the reviewer."""
from __future__ import annotations

import re
from pathlib import Path

from .sqlinfo import analyze, fingerprint


def _prefix(first: str, update: str) -> str | None:
    """Match an INSERT OR IGNORE to the exact UPDATE key slots, including composite keys."""
    match = re.fullmatch(r'INSERT OR IGNORE INTO "(\w+)" \(([^)]+)\) VALUES \(([^)]+)\)', first)
    if not match or not update.startswith(f'UPDATE "{match[1]}" SET '):
        return None
    keys = match[2].split(", ")
    if (match[3].split(", ") != ["?"] * len(keys) or len(set(keys)) != len(keys)
            or not all(re.fullmatch(r'"[A-Za-z_]\w*"', k) for k in keys)):
        return None
    before, _, where = update.partition(" WHERE ")
    predicates = where.split(" AND ")
    if sorted(predicates) != sorted(k + " = ?" for k in keys):
        return None
    params = [f"${before.count('?') + 1 + predicates.index(k + ' = ?')}" for k in keys]
    return first[:match.start(3)] + ", ".join(params) + ")"


def attach(root: Path, inv: dict) -> None:
    if not (inv.get("access_review") or {}).get("drivers", {}).get("sqlite"):
        return
    import sqlglot
    from importlib.metadata import version
    from .sqlite_capture import capture
    from .discover.schema import find_tables
    from .discover import summarize

    from . import row_evidence
    row_evidence.support(root, inv)
    ddl, calls = capture(root, inv)
    if not ddl and not calls:
        return
    library_version = version("sqlite-utils")
    tables = inv.setdefault("tables", [])
    known = {t["name"].lower() for t in tables}
    for name, (sql, source) in ddl.items():
        if name.lower() in known:
            continue
        try:
            text = sqlglot.parse_one(sql, read="sqlite").sql("sqlite")
        except sqlglot.errors.SqlglotError:
            continue
        parsed = find_tables("library.sql", text + ";")
        if len(parsed) == 1 and parsed[0].name == name:
            table = parsed[0]
            table.defined_at = [source]
            table.name_basis, table.schema_source = "orm", "library"
            tables.append(table.to_dict())
            known.add(name.lower())

    from .access_review import digest
    schema_keys = {t["name"].lower(): digest(t) for t in tables}
    for site in inv["call_sites"]:
        raw = calls.get(site["id"])
        if not raw or site.get("engine") != "sqlite" or not site.get("access_method"):
            continue
        batch = raw if isinstance(raw, list) else [raw]
        parts = [analyze(s, "sqlite") for s in batch]
        info = parts[-1]
        read = site["access_method"]["operation"] == "read"
        expected = "select" if read else "insert" if len(parts) == 1 else "update"
        if ((read and len(parts) != 1) or len(parts) > 2 or not all(p.parse_ok for p in parts) or len(info.tables) != 1
                or info.tables[0].lower() not in known or info.kind != expected):
            continue
        h = info.sql_hash
        if len(parts) == 2:
            prefix = _prefix(parts[0].normalized, info.normalized)
            if not prefix:
                continue
            site["insert_before_update"] = prefix
            h = fingerprint(parts[0].sql_hash, h, "upsert")
        # A changed supporting assertion or library release must not inherit an
        # earlier outcome by site id when the production file is unchanged.
        site["id"] = digest([site["stable_id"], batch, schema_keys[info.tables[0].lower()], library_version])[:12]
        site.update(statement=info.kind, tables=info.tables, writes=[] if read else info.tables,
                    flags=info.flags, sql=info.normalized, sql_hash=h, resolution="orm", parse_ok=True,
                    library_trace={"representative": True, "statements": batch, "version": library_version})
    if "summary" in inv:
        counts = summarize(inv["call_sites"], tables, 0, 0, [])
        inv["summary"].update({k: v for k, v in counts.items() if k.startswith("by_") or k in ("flags", "tables_defined")})
